"""Normalize published annotations and convert values at the operation boundary."""

from __future__ import annotations
import __future__

import ast
import builtins
import inspect
import re
import sys
import textwrap
import types
import typing
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from math import isfinite
from typing import TypeAlias, cast, get_args, get_origin

#: A recursive export of plain string-keyed dicts, lists and finite scalars.
#: Strings are copied verbatim; aliases may repeat, but cycles and nesting
#: beyond 32 container levels are rejected. Use this annotation explicitly.
LexicalValue: TypeAlias = (
    dict[str, "LexicalValue"] | list["LexicalValue"] | str | int | float | bool | None
)


@dataclass(frozen=True, slots=True)
class OperationType:
    """An immutable structural contract for an operation parameter or result.

    ``kind`` is one of ``str``, ``bool``, ``int``, ``float``, ``decimal``,
    ``null``, ``list``, ``tuple``, ``record`` or ``lexical``. ``nullable``
    also permits ``None``. ``items`` describes the element of a list or
    each position in a fixed tuple. Record ``fields`` are ordered
    ``(name, type, required)`` triples.

    On the wire, tuples are arrays and exact decimals are finite ASCII
    decimal strings (including optional exponents). A decimal result uses
    ``str()`` on the :class:`decimal.Decimal`, preserving trailing zeros
    and signed zero. ``lexical`` follows :data:`~pyxsd.operations.LexicalValue`.
    """

    kind: str
    nullable: bool = False
    items: tuple[OperationType, ...] = ()
    fields: tuple[tuple[str, OperationType, bool], ...] = ()


_SCALARS = (
    (str, "str"),
    (bool, "bool"),
    (int, "int"),
    (float, "float"),
    (Decimal, "decimal"),
    (None, "null"),
    (type(None), "null"),
)
_PLAIN_SCALARS = {"str": str, "bool": bool, "int": int}


# Only introspect real typing objects; even isinstance() on an arbitrary
# annotation can otherwise invoke its custom __class__ descriptor.
class _Record(typing.TypedDict):
    pass


_TYPED_DICT_META = type(_Record)
_QUALIFIER = type(typing.Required[int])
_TYPING_LIST = vars(typing)["List"]
_TYPING_TUPLE = vars(typing)["Tuple"]
_TYPING_UNION = typing.Union
_GENERIC_IDENTITIES = {
    id(types.GenericAlias),
    id(type(int | str)),
    id(type(_TYPING_UNION[int, str])),
    id(type(_TYPING_LIST[int])),
}
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_LEXICAL_DEPTH = 32
_MISSING = object()


def _class_dict(cls: type) -> Mapping[str, object]:
    # Bypass class-level descriptors, including custom metaclass lookups.
    return type.__dict__["__dict__"].__get__(cls)


def _source_definition(declaration: types.FunctionType | type) -> ast.stmt:
    try:
        source = textwrap.dedent(inspect.getsource(declaration))
    except (OSError, TypeError) as exc:
        raise TypeError("annotation source unavailable; supply stringized annotations") from exc
    return ast.parse(source).body[0]


def _function_annotations(function: types.FunctionType) -> Mapping[str, object]:
    annotate = getattr(function, "__annotate__", None)
    if annotate is None:
        return function.__annotations__

    # Future annotations are literal strings, even on Python 3.14+. Do
    # not call a user-supplied annotate hook posing as compiler output.
    if (
        function.__code__.co_flags & __future__.annotations.compiler_flag
        and isinstance(annotate, types.FunctionType)
        and annotate.__code__.co_name == "__annotate__"
    ):
        return function.__annotations__

    # Native deferred annotations may execute arbitrary expressions even
    # when requested in STRING format. Read syntax from source instead.
    definition = _source_definition(function)
    assert isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef))
    args = definition.args
    result = {
        arg.arg: ast.unparse(arg.annotation)
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        if arg.annotation is not None
    }
    if definition.returns is not None:
        result["return"] = ast.unparse(definition.returns)
    return result


def _record_annotations(record: type) -> dict[str, tuple[str, object]]:
    namespace = _class_dict(record)
    module = cast(str, namespace["__module__"])
    annotations = namespace.get("__annotations__")
    if isinstance(annotations, dict):
        return {
            name: (
                (annotation.__forward_module__ or module)
                if type(annotation) is typing.ForwardRef
                else module,
                annotation,
            )
            for name, annotation in annotations.items()
        }

    # On Python 3.14+ TypedDict stores its combined annotations in an
    # evaluation hook. Follow the real record bases and read local syntax.
    definition = _source_definition(record)
    assert isinstance(definition, ast.ClassDef)
    fields: dict[str, tuple[str, object]] = {}
    for base in cast(tuple[type, ...], namespace["__orig_bases__"]):
        if type(base) is _TYPED_DICT_META:
            fields.update(_record_annotations(base))
    for statement in definition.body:
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            fields[statement.target.id] = (module, ast.unparse(statement.annotation))
    return fields


class _AnnotationReader:
    def __init__(self, globals_: Mapping[str, object], records: tuple[int, ...] = ()) -> None:
        self.globals = globals_
        self.records = records

    def read(self, value: object) -> OperationType:
        if value is LexicalValue:
            return OperationType("lexical")
        for scalar, kind in _SCALARS:
            if value is scalar:
                return OperationType(kind)
        if type(value) is typing.ForwardRef:
            return self.read(value.__forward_arg__)
        if type(value) is str:
            return self._syntax(self._expression(value))
        if type(value) is _TYPED_DICT_META:
            return self._record(cast(type, value))
        if id(type(value)) in _GENERIC_IDENTITIES:
            return self._compound(get_origin(value), get_args(value))
        raise TypeError("unsupported or missing annotation")

    def _expression(self, expression: str) -> ast.expr:
        try:
            return ast.parse(expression, mode="eval").body
        except SyntaxError as exc:
            raise TypeError("invalid annotation syntax") from exc

    def _symbol(self, expression: ast.expr) -> object:
        if isinstance(expression, ast.Name):
            return self.globals.get(expression.id, vars(builtins).get(expression.id, _MISSING))
        if isinstance(expression, ast.Attribute):
            owner = self._symbol(expression.value)
            if type(owner) is types.ModuleType:
                return vars(owner).get(expression.attr, _MISSING)
        raise TypeError("unsupported annotation name")

    def _syntax(self, syntax: ast.expr) -> OperationType:
        if isinstance(syntax, ast.Constant):
            return self.read(syntax.value)
        if isinstance(syntax, ast.BinOp) and isinstance(syntax.op, ast.BitOr):
            return self._compound(typing.Union, (syntax.left, syntax.right))
        if isinstance(syntax, ast.Subscript):
            elements = syntax.slice.elts if isinstance(syntax.slice, ast.Tuple) else (syntax.slice,)
            return self._compound(self._symbol(syntax.value), tuple(elements))
        return self.read(self._symbol(syntax))

    def _part(self, value: object) -> OperationType:
        if issubclass(type(value), ast.expr):
            return self._syntax(cast(ast.expr, value))
        return self.read(value)

    def _compound(self, origin: object, args: tuple[object, ...]) -> OperationType:
        if origin is list or origin is _TYPING_LIST:
            if len(args) == 1:
                return OperationType("list", items=(self._part(args[0]),))
        elif origin is tuple or origin is _TYPING_TUPLE:
            return OperationType("tuple", items=tuple(map(self._part, args)))
        elif origin is typing.Optional and len(args) == 1:
            (item,) = args
            return self._nullable(self._part(item))
        elif origin is typing.Union or origin is types.UnionType:
            items = tuple(map(self._part, args))
            if len(items) == 2 and sum(item.kind == "null" for item in items) == 1:
                return self._nullable(next(item for item in items if item.kind != "null"))
        raise TypeError("unsupported or ambiguous compound annotation")

    @staticmethod
    def _nullable(item: OperationType) -> OperationType:
        return OperationType(item.kind, True, item.items, item.fields)

    def _record(self, record: type) -> OperationType:
        if id(record) in self.records:
            raise TypeError("recursive TypedDict annotation; use LexicalValue for lexical exports")
        namespace = _class_dict(record)
        seen = (*self.records, id(record))
        fields = []
        for name, (module, annotation) in _record_annotations(record).items():
            reader = _AnnotationReader(vars(sys.modules[module]), seen)
            required = name in namespace["__required_keys__"]  # type: ignore[operator]
            if type(annotation) is str:
                annotation = reader._expression(annotation)
            if type(annotation) is typing.ForwardRef:
                annotation = reader._expression(annotation.__forward_arg__)
            values: tuple[object, ...]
            if type(annotation) is ast.Subscript:
                qualifier = reader._symbol(annotation.value)
                values = (annotation.slice,)
            elif type(annotation) is _QUALIFIER:
                qualifier, values = get_origin(annotation), get_args(annotation)
            else:
                qualifier, values = None, ()
            if qualifier is typing.Required or qualifier is typing.NotRequired:
                required = qualifier is typing.Required
                (annotation,) = values
            fields.append((name, reader._part(annotation), required))
        return OperationType("record", fields=tuple(fields))


def _convert(contract: OperationType, value: object, path: str, *, wire_input: bool) -> object:
    kind = contract.kind
    if value is None and (contract.nullable or kind == "null"):
        return None
    if kind == "lexical":
        return _lexical(value, path, set(), 0)
    if kind == "decimal":
        if wire_input and type(value) is str and _DECIMAL.fullmatch(value):
            try:
                return Decimal(value, context=Context(traps=[InvalidOperation]))
            except InvalidOperation as exc:
                raise TypeError(f"{path}: expected a finite decimal string") from exc
        if not wire_input and type(value) is Decimal and value.is_finite():
            return str(value)
        raise TypeError(f"{path}: expected a finite decimal {'string' if wire_input else 'value'}")
    if kind == "float" and (type(value) is int or type(value) is float):
        try:
            number = float(value)
        except OverflowError as exc:
            raise TypeError(f"{path}: expected a finite float") from exc
        if isfinite(number):
            return number
        raise TypeError(f"{path}: expected a finite float")
    if _PLAIN_SCALARS.get(kind) is type(value):
        return value
    if kind == "list" and type(value) is list:
        return [
            _convert(contract.items[0], item, f"{path}[{index}]", wire_input=wire_input)
            for index, item in enumerate(value)
        ]
    if (
        kind == "tuple"
        and type(value) is (list if wire_input else tuple)
        and len(value) == len(contract.items)
    ):
        items = [
            _convert(subtype, item, f"{path}[{index}]", wire_input=wire_input)
            for index, (subtype, item) in enumerate(zip(contract.items, value, strict=True))
        ]
        return tuple(items) if wire_input else items
    if kind == "record" and type(value) is dict:
        fields = {name: (subtype, required) for name, subtype, required in contract.fields}
        if any(type(name) is not str or name not in fields for name in value):
            raise TypeError(f"{path}: unexpected record field")
        result = {}
        for name, (subtype, required) in fields.items():
            if name in value:
                result[name] = _convert(
                    subtype, value[name], f"{path}[{name!r}]", wire_input=wire_input
                )
            elif required:
                raise TypeError(f"{path}: missing record field {name!r}")
        return result
    raise TypeError(f"{path}: expected {kind}")


def _lexical(value: object, path: str, active: set[int], depth: int) -> LexicalValue:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if type(value) is float:
        if isfinite(value):
            return value
        raise TypeError(f"{path}: expected a finite lexical number")
    if type(value) is not dict and type(value) is not list:
        raise TypeError(f"{path}: expected lexical scalar, list or string-keyed dict")
    if id(value) in active:
        raise TypeError(f"{path}: lexical cycle")
    if depth == _LEXICAL_DEPTH:
        raise TypeError(f"{path}: lexical nesting exceeds maximum depth {_LEXICAL_DEPTH}")
    active.add(id(value))
    if type(value) is list:
        result: LexicalValue = [
            _lexical(item, f"{path}[{index}]", active, depth + 1)
            for index, item in enumerate(value)
        ]
    else:
        result = {}
        for name, item in cast(dict[object, object], value).items():
            if type(name) is not str:
                raise TypeError(f"{path}: lexical keys must be strings")
            result[name] = _lexical(item, f"{path}[{name!r}]", active, depth + 1)
    active.remove(id(value))
    return result
