"""Safe, bounded native YAML 1.1 values using PyYAML's safe loader only.

PyYAML is an optional dependency, imported lazily inside the decoding
functions. The loader is a local :class:`yaml.SafeLoader` subclass that keeps
only safe standard constructors, rejects duplicate mapping keys, sets,
complex mapping keys, unknown tags, recursive aliases, and every structural
budget with source marks before returning native values.

Scalars keep PyYAML's YAML 1.1 interpretation: ``yes``/``no``/``on``/``off``
booleans, leading-zero octal integers, sexagesimal numbers, binary64 floats
including ``.nan`` and the infinities, timestamps as :class:`date` and
:class:`datetime`, and ``!!binary`` as :class:`bytes`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import IO, Any, NamedTuple, TypeAlias

from pyxsd.schemaless.errors import YamlLimitError, YamlParseError
from pyxsd.source_spans import SourceIndex

#: A scalar that may appear as a native YAML value or mapping key.
_YamlScalar: TypeAlias = bool | int | float | str | bytes | date | datetime | None

#: A safe native YAML value.
#:
#: Values are ``None``, booleans, integers, binary64 floats, strings, bytes
#: from ``!!binary``, dates and date-times, lists, and dictionaries whose keys
#: are safe scalar values. Sets, complex mapping keys, tuples, and arbitrary
#: Python objects never appear.
NativeYamlValue: TypeAlias = (
    _YamlScalar | list["NativeYamlValue"] | dict[_YamlScalar, "NativeYamlValue"]
)

_YamlSource: TypeAlias = str | bytes | bytearray | memoryview | IO[str] | IO[bytes]

_STREAM_CHUNK = 65536
_MEMORY = "<memory>"

_SCALAR_TAGS = frozenset(
    {
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:str",
        "tag:yaml.org,2002:timestamp",
        "tag:yaml.org,2002:binary",
    }
)
_SEQ_TAG = "tag:yaml.org,2002:seq"
_MAP_TAG = "tag:yaml.org,2002:map"
_SET_TAG = "tag:yaml.org,2002:set"


@dataclass(frozen=True, slots=True)
class YamlLimits:
    """Optional budgets for one native YAML input.

    Every bound is inclusive and positive, and ``None`` leaves it unset:

    - ``max_bytes`` counts input bytes (UTF-8 for text, the buffer length for
      binary buffers, and the bytes read from a stream).
    - ``max_documents`` counts documents in a stream.
    - ``max_aliases`` counts alias references across the input.
    - ``max_depth`` counts nesting with each document root at depth one,
      following aliases at the depth where they occur.
    - ``max_nodes`` counts distinct scalar, sequence, and mapping nodes across
      all documents; alias references are not new nodes.
    - ``max_mapping_entries`` bounds the entry count of each mapping.
    - ``max_scalar_bytes`` bounds each scalar's decoded content in bytes:
      strings by the UTF-8 length of their decoded value (escapes and folding
      included), ``!!binary`` scalars by their decoded byte length, and other
      scalar kinds by the UTF-8 length of their scalar text. Surrogate text
      that cannot be encoded as UTF-8 raises a located
      :class:`~pyxsd.schemaless.errors.YamlParseError` when this budget is
      active.
    - ``max_projection_values`` is the output budget used by an explicit JSON
      projection.
    """

    max_bytes: int | None = None
    max_documents: int | None = None
    max_aliases: int | None = None
    max_depth: int | None = None
    max_nodes: int | None = None
    max_mapping_entries: int | None = None
    max_scalar_bytes: int | None = None
    max_projection_values: int | None = None

    def __post_init__(self) -> None:
        for name in (
            "max_bytes",
            "max_documents",
            "max_aliases",
            "max_depth",
            "max_nodes",
            "max_mapping_entries",
            "max_scalar_bytes",
            "max_projection_values",
        ):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
            ):
                raise ValueError(f"{name} must be a positive integer or None")


class _DecodedDocument(NamedTuple):
    """One decoded document's native value, root mark, and exact source bytes."""

    value: NativeYamlValue
    line: int
    column: int
    content: bytes


class _YamlSourceIndex(SourceIndex):
    """A :class:`SourceIndex`-shaped record of one document's source bytes.

    YAML has no XML element paths, so :meth:`span` and :meth:`extract` find
    nothing; ``source``, ``content``, and ``digest`` describe the document's
    exact UTF-8 source slice.
    """

    def __init__(self, source: str, content: bytes) -> None:
        self.source = source
        self._content = content
        self._digest = hashlib.sha256(content).hexdigest()
        self._spans: dict[Any, Any] = {}


class _NodeBudget:
    """Shared node count across all documents of one input."""

    __slots__ = ("limits", "nodes")

    def __init__(self, limits: YamlLimits) -> None:
        self.limits = limits
        self.nodes = 0


def _import_yaml() -> Any:
    """Import PyYAML lazily, naming the optional extra when it is missing."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:
        from pyxsd.pipeline.errors import CapabilityUnavailable, Remediation

        raise CapabilityUnavailable(
            "yaml-unavailable",
            "YAML support requires PyYAML via the pyxsd[yaml] extra",
            remediation=Remediation(
                "Install PyYAML with the pyxsd[yaml] extra",
            ),
        ) from exc
    return yaml


def _source_name(source: object) -> str:
    """Name a YAML source without treating YAML text as a path."""
    name = getattr(source, "name", None)
    return name if isinstance(name, str) else _MEMORY


def _located(
    source_name: str,
    message: str,
    line: int | None = None,
    column: int | None = None,
) -> str:
    """Prefix a diagnostic with a non-anonymous source and a source mark."""
    if source_name != _MEMORY:
        message = f"{source_name}: {message}"
    if line is not None:
        message = f"{message} at line {line}, column {column}"
    return message


def _parse_error(
    source_name: str,
    message: str,
    *,
    line: int | None = None,
    column: int | None = None,
) -> YamlParseError:
    """Build one located YAML parse error."""
    return YamlParseError(
        _located(source_name, message, line, column),
        source=source_name,
        line=line,
        column=column,
    )


def _position(mark: Any) -> tuple[int, int]:
    """Convert a PyYAML mark into a one-based line and column."""
    return mark.line + 1, mark.column + 1


def _check_byte_budget(size: int, max_bytes: int | None, source_name: str) -> None:
    if max_bytes is not None and size > max_bytes:
        raise YamlLimitError(_located(source_name, f"the YAML input exceeds max_bytes={max_bytes}"))


def _utf8_bytes(text: str, source_name: str) -> bytes:
    """Encode text for byte accounting, rejecting surrogate code points."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise _parse_error(source_name, f"the YAML source is not valid UTF-8: {exc}") from exc


def _decode_utf8(raw: bytes, source_name: str) -> str:
    """Decode binary YAML as strict UTF-8, removing a leading byte order mark."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _parse_error(source_name, f"the YAML source is not valid UTF-8: {exc}") from exc


def _checked_text(text: str, max_bytes: int | None, source_name: str) -> str:
    """Validate in-memory text and charge its UTF-8 length to the byte budget."""
    text = str.__str__(text)
    if text.isascii():
        _check_byte_budget(len(text), max_bytes, source_name)
        return text
    _check_byte_budget(len(_utf8_bytes(text, source_name)), max_bytes, source_name)
    return text


def _read_stream(read: Any, max_bytes: int | None, source_name: str) -> str:
    """Read a stream once, rejecting mixed chunks and enforcing byte budgets."""
    text_parts: list[str] = []
    byte_parts = bytearray()
    mode: str | None = None
    total = 0
    while True:
        chunk = read(_STREAM_CHUNK)
        if isinstance(chunk, str):
            chunk = str.__str__(chunk)
            if chunk == "":
                break
            if mode == "bytes":
                raise _parse_error(
                    source_name, "the YAML source stream mixes text and bytes chunks"
                )
            mode = "text"
            total += len(_utf8_bytes(chunk, source_name))
            _check_byte_budget(total, max_bytes, source_name)
            text_parts.append(chunk)
        elif isinstance(chunk, (bytes, bytearray, memoryview)):
            with memoryview(chunk) as view:
                data = bytes(view)
            if not data:
                break
            if mode == "text":
                raise _parse_error(
                    source_name, "the YAML source stream mixes text and bytes chunks"
                )
            mode = "bytes"
            total += len(data)
            _check_byte_budget(total, max_bytes, source_name)
            byte_parts.extend(data)
        else:
            raise _parse_error(
                source_name,
                "the YAML source stream returned an unsupported chunk type: "
                f"{type(chunk).__name__}",
            )
    if mode == "text":
        return "".join(text_parts).removeprefix("\ufeff")
    return _decode_utf8(bytes(byte_parts), source_name)


def _read_source(source: _YamlSource, limits: YamlLimits, source_name: str) -> str:
    """Materialize a YAML source as text under the optional byte budget."""
    if isinstance(source, str):
        return _checked_text(source, limits.max_bytes, source_name).removeprefix("\ufeff")
    if isinstance(source, (bytes, bytearray, memoryview)):
        with memoryview(source) as view:
            _check_byte_budget(view.nbytes, limits.max_bytes, source_name)
            raw = bytes(view)
        return _decode_utf8(raw, source_name)
    read = getattr(source, "read", None)
    if read is None or not callable(read):
        raise TypeError(
            "YAML source must be str, bytes, bytearray, memoryview, or a readable stream, "
            f"not {type(source).__name__}"
        )
    return _read_stream(read, limits.max_bytes, source_name)


def _yaml_error_details(exc: Exception) -> tuple[int | None, int | None, str]:
    """Extract a one-based problem position and single-line detail from PyYAML."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    if mark is None:
        line: int | None = None
        column: int | None = None
    else:
        line = mark.line + 1
        column = mark.column + 1
    problem = getattr(exc, "problem", None)
    detail = problem if isinstance(problem, str) and problem else str(exc).strip()
    return line, column, detail


def _make_loader_class(yaml_module: Any) -> Any:
    """Build a local SafeLoader subclass for one optional PyYAML import.

    The subclass inherits only ``SafeLoader``'s safe constructors; it never
    registers an additional constructor and never mutates the global class.
    The alias budget and alias reference marks live on this loader instance.
    """
    AliasEvent = yaml_module.AliasEvent

    class _BoundedSafeLoader(yaml_module.SafeLoader):
        def __init__(
            self,
            stream: str,
            *,
            source_name: str,
            limits: YamlLimits,
            alias_marks: dict[int, tuple[int, int]],
        ) -> None:
            self._yaml_source_name = source_name
            self._yaml_max_aliases = limits.max_aliases
            self._yaml_alias_count = 0
            self._yaml_alias_marks = alias_marks
            super().__init__(stream)

        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(AliasEvent):
                event = self.peek_event()
                maximum = self._yaml_max_aliases
                if maximum is not None and self._yaml_alias_count >= maximum:
                    line = event.start_mark.line + 1
                    column = event.start_mark.column + 1
                    raise YamlLimitError(
                        _located(
                            self._yaml_source_name,
                            f"the YAML input exceeds max_aliases={maximum}",
                            line,
                            column,
                        )
                    )
                self._yaml_alias_count += 1
                node = super().compose_node(parent, index)
                self._yaml_alias_marks.setdefault(
                    id(node),
                    (event.start_mark.line + 1, event.start_mark.column + 1),
                )
                return node
            return super().compose_node(parent, index)

    return _BoundedSafeLoader


class _NodeBuilder:
    """Validate and construct one document's composed YAML node graph."""

    __slots__ = (
        "_alias_marks",
        "_budget",
        "_limits",
        "_loader",
        "_mapping_node",
        "_scalar_node",
        "_sequence_node",
        "_source_name",
        "_yaml_errors",
    )

    def __init__(
        self,
        yaml_module: Any,
        loader: Any,
        *,
        source_name: str,
        limits: YamlLimits,
        budget: _NodeBudget,
        alias_marks: dict[int, tuple[int, int]],
    ) -> None:
        self._scalar_node = yaml_module.ScalarNode
        self._sequence_node = yaml_module.SequenceNode
        self._mapping_node = yaml_module.MappingNode
        self._yaml_errors = yaml_module.YAMLError
        self._loader = loader
        self._source_name = source_name
        self._limits = limits
        self._budget = budget
        self._alias_marks = alias_marks

    def build(self, root: Any) -> NativeYamlValue:
        inspected = self._inspect(root)
        height, line, column = inspected[root]
        max_depth = self._limits.max_depth
        if max_depth is not None and height > max_depth:
            raise YamlLimitError(
                _located(
                    self._source_name,
                    f"the YAML input exceeds max_depth={max_depth}",
                    line,
                    column,
                )
            )
        return self._construct(root)

    def _check_tag(self, node: Any) -> None:
        tag = node.tag
        if tag == _SET_TAG:
            line, column = _position(node.start_mark)
            raise _parse_error(
                self._source_name,
                "YAML sets are not supported",
                line=line,
                column=column,
            )
        if isinstance(node, self._scalar_node) and tag in _SCALAR_TAGS:
            return
        if isinstance(node, self._sequence_node) and tag == _SEQ_TAG:
            return
        if isinstance(node, self._mapping_node) and tag == _MAP_TAG:
            return
        line, column = _position(node.start_mark)
        raise _parse_error(
            self._source_name,
            f"unknown tag {tag!r}: unsupported YAML tag",
            line=line,
            column=column,
        )

    def _check_scalar_bytes(self, node: Any, value: NativeYamlValue) -> None:
        max_bytes = self._limits.max_scalar_bytes
        if max_bytes is None:
            return
        line, column = _position(node.start_mark)
        if isinstance(value, bytes):
            size = len(value)
        else:
            text = value if isinstance(value, str) else node.value
            try:
                size = len(text.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise _parse_error(
                    self._source_name,
                    f"the YAML scalar is not valid UTF-8: {exc}",
                    line=line,
                    column=column,
                ) from exc
        if size > max_bytes:
            raise YamlLimitError(
                _located(
                    self._source_name,
                    f"the YAML scalar exceeds max_scalar_bytes={max_bytes}",
                    line,
                    column,
                )
            )

    def _inspect(self, root: Any) -> dict[Any, tuple[int, int, int]]:
        """Validate tags, keys, entries, budgets and compute graph heights."""
        info: dict[Any, tuple[int, int, int]] = {}
        active: set[Any] = set()
        stack: list[tuple[Any, bool]] = [(root, False)]
        while stack:
            node, expanded = stack.pop()
            if node in info:
                continue
            if expanded:
                active.discard(node)
                if isinstance(node, self._sequence_node):
                    children = node.value
                else:
                    children = [child for pair in node.value for child in pair]
                if children:
                    best = max(info[child][0] for child in children)
                    deepest = next(info[child][1:] for child in children if info[child][0] == best)
                    info[node] = (best + 1, deepest[0], deepest[1])
                else:
                    line, column = _position(node.start_mark)
                    info[node] = (1, line, column)
                continue
            if node in active:
                line, column = self._alias_marks.get(id(node), _position(node.start_mark))
                raise _parse_error(
                    self._source_name,
                    "recursive alias: the YAML value contains a cycle",
                    line=line,
                    column=column,
                )
            self._check_tag(node)
            line, column = _position(node.start_mark)
            self._budget.nodes += 1
            max_nodes = self._limits.max_nodes
            if max_nodes is not None and self._budget.nodes > max_nodes:
                raise YamlLimitError(
                    _located(
                        self._source_name,
                        f"the YAML input exceeds max_nodes={max_nodes}",
                        line,
                        column,
                    )
                )
            if isinstance(node, self._scalar_node):
                info[node] = (1, line, column)
                continue
            if isinstance(node, self._sequence_node):
                children = node.value
            else:
                max_entries = self._limits.max_mapping_entries
                if max_entries is not None and len(node.value) > max_entries:
                    raise YamlLimitError(
                        _located(
                            self._source_name,
                            f"the YAML mapping exceeds max_mapping_entries={max_entries}",
                            line,
                            column,
                        )
                    )
                for key_node, _value_node in node.value:
                    if not isinstance(key_node, self._scalar_node):
                        key_line, key_column = _position(key_node.start_mark)
                        raise _parse_error(
                            self._source_name,
                            "complex YAML mapping keys are not supported; "
                            "mapping keys must be scalar values",
                            line=key_line,
                            column=key_column,
                        )
                children = [child for pair in node.value for child in pair]
            active.add(node)
            stack.append((node, True))
            for child in reversed(children):
                stack.append((child, False))
        return info

    def _construct(self, root: Any) -> NativeYamlValue:
        """Construct one owned native value graph with shared alias values."""
        values: dict[Any, NativeYamlValue] = {}
        stack: list[tuple[Any, bool]] = [(root, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                if isinstance(node, self._scalar_node):
                    values[node] = self._construct_scalar(node)
                elif isinstance(node, self._sequence_node):
                    values[node] = [values[child] for child in node.value]
                else:
                    mapping: dict[Any, NativeYamlValue] = {}
                    for key_node, value_node in node.value:
                        key = values[key_node]
                        if key in mapping:
                            line, column = _position(key_node.start_mark)
                            raise _parse_error(
                                self._source_name,
                                f"duplicate key {key!r} in the YAML mapping",
                                line=line,
                                column=column,
                            )
                        mapping[key] = values[value_node]
                    values[node] = mapping
                continue
            if node in values:
                continue
            stack.append((node, True))
            if isinstance(node, self._scalar_node):
                continue
            if isinstance(node, self._sequence_node):
                for child in reversed(node.value):
                    stack.append((child, False))
            else:
                for key_node, value_node in reversed(node.value):
                    stack.append((value_node, False))
                    stack.append((key_node, False))
        return values[root]

    def _construct_scalar(self, node: Any) -> NativeYamlValue:
        constructor = self._loader.yaml_constructors[node.tag]
        try:
            value: NativeYamlValue = constructor(self._loader, node)
        except (
            self._yaml_errors,
            ValueError,
            OverflowError,
            UnicodeError,
            AttributeError,
            KeyError,
            TypeError,
        ) as exc:
            line, column = _position(node.start_mark)
            problem = getattr(exc, "problem", None)
            detail = problem if isinstance(problem, str) and problem else str(exc)
            raise _parse_error(self._source_name, detail, line=line, column=column) from exc
        self._check_scalar_bytes(node, value)
        return value


def _decode_document(
    yaml_module: Any,
    loader: Any,
    node: Any,
    *,
    source_name: str,
    limits: YamlLimits,
    budget: _NodeBudget,
    alias_marks: dict[int, tuple[int, int]],
    text: str,
) -> _DecodedDocument:
    builder = _NodeBuilder(
        yaml_module,
        loader,
        source_name=source_name,
        limits=limits,
        budget=budget,
        alias_marks=alias_marks,
    )
    value = builder.build(node)
    line, column = _position(node.start_mark)
    content = text[node.start_mark.index : node.end_mark.index].encode("utf-8")
    return _DecodedDocument(value=value, line=line, column=column, content=content)


def _decode_yaml_documents(
    source: _YamlSource,
    *,
    limits: YamlLimits | None,
    single: bool,
) -> tuple[str, tuple[_DecodedDocument, ...]]:
    budgets = limits if limits is not None else YamlLimits()
    source_name = _source_name(source)
    text = _read_source(source, budgets, source_name)
    yaml_module = _import_yaml()
    loader_class = _make_loader_class(yaml_module)
    alias_marks: dict[int, tuple[int, int]] = {}
    budget = _NodeBudget(budgets)
    documents: list[_DecodedDocument] = []
    try:
        loader = loader_class(
            text,
            source_name=source_name,
            limits=budgets,
            alias_marks=alias_marks,
        )
        try:
            while loader.check_node():
                if single and documents:
                    event = loader.peek_event()
                    line, column = _position(event.start_mark)
                    raise _parse_error(
                        source_name,
                        "expected exactly one YAML document, found another",
                        line=line,
                        column=column,
                    )
                if (
                    not single
                    and budgets.max_documents is not None
                    and len(documents) >= budgets.max_documents
                ):
                    event = loader.peek_event()
                    line, column = _position(event.start_mark)
                    raise YamlLimitError(
                        _located(
                            source_name,
                            f"the YAML input exceeds max_documents={budgets.max_documents}",
                            line,
                            column,
                        )
                    )
                alias_marks.clear()
                node = loader.get_node()
                documents.append(
                    _decode_document(
                        yaml_module,
                        loader,
                        node,
                        source_name=source_name,
                        limits=budgets,
                        budget=budget,
                        alias_marks=alias_marks,
                        text=text,
                    )
                )
        finally:
            loader.dispose()
    except yaml_module.YAMLError as exc:
        error_line, error_column, detail = _yaml_error_details(exc)
        raise _parse_error(source_name, detail, line=error_line, column=error_column) from exc
    except RecursionError as exc:
        raise YamlLimitError(
            _located(source_name, "the YAML input exceeds the host parser recursion limit")
        ) from exc
    if single and not documents:
        raise _parse_error(source_name, "expected exactly one YAML document, found none")
    return source_name, tuple(documents)


def _container_items(value: Any) -> Iterator[tuple[Any, Any]]:
    if isinstance(value, dict):
        return iter(value.items())
    return iter(enumerate(value))


def _copy_yaml_data(value: NativeYamlValue) -> NativeYamlValue:
    """Return an independent copy, preserving shared acyclic alias containers."""
    if not isinstance(value, (dict, list)):
        return value
    root: NativeYamlValue = {} if isinstance(value, dict) else []
    memo: dict[int, Any] = {id(value): root}
    stack: list[tuple[Any, Any, Iterator[tuple[Any, Any]]]] = [
        (value, root, _container_items(value))
    ]
    while stack:
        _source, target, items = stack[-1]
        try:
            key, child = next(items)
        except StopIteration:
            stack.pop()
            continue
        if isinstance(child, (dict, list)):
            copied = memo.get(id(child))
            if copied is None:
                copied = {} if isinstance(child, dict) else []
                memo[id(child)] = copied
                stack.append((child, copied, _container_items(child)))
        else:
            copied = child
        if isinstance(target, list):
            target.append(copied)
        else:
            target[key] = copied
    return root


__all__ = ["NativeYamlValue", "YamlLimits"]
