"""Explicit projection from native JSON or native TOML into XML.

A :class:`~pyxsd.schemaless.json_document.JsonDocument` never turns its native
value into XML on its own. :meth:`JsonDocument.to_xml` asks for one explicit
:class:`XmlMapping`, which names the root element and applies rules by JSON
Pointer. Element-first is the conservative default. Compact mapping turns
scalar object properties into attributes unless a rule selects another kind.

A :class:`~pyxsd.schemaless.toml_document.TomlDocument` projects through the
same mapping, rules, and projector with :meth:`TomlDocument.to_xml`. Its
scalars take their XSD-compatible lexical forms, and only a mapping without
JSON Schema or OpenAPI guidance applies, because that guidance is evaluated
against a JSON document.

The projection is one-way. It reads authoritative native storage, builds a
fresh :class:`~pyxsd.schemaless.document.SchemalessDocument` with no source
bytes, and never writes edits back to the native document. JSON Pointer pins
are a separate addressing language and are not carried into the XML tree.
Fatal mapping problems raise
:class:`~pyxsd.schemaless.errors.XmlMappingError` with structured diagnostics;
information the XML shape cannot retain is reported as a non-fatal warning on
the derived document's report.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, field, replace
from decimal import Decimal
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn, TypeAlias, cast
from xml.etree import ElementTree as ET
from xml.parsers import expat

from pyxsd.locations import DataLocation
from pyxsd.namespaces import XML_NS, XSI_NS, NamespaceContext, clark, namespace_of
from pyxsd.schemaless.document import SchemalessDocument
from pyxsd.schemaless.errors import ScalarTypeError, XmlMappingError
from pyxsd.schemaless.format_types import schema_format_adapter
from pyxsd.schemaless.json_document import _typed_scalar
from pyxsd.schemaless.json_values import NativeJsonValue, encode_json
from pyxsd.schemaless.json_xdm import _ScalarValue, _schema_scalar_text, escape_pointer_segment
from pyxsd.schemaless.nodes import NodeMapping
from pyxsd.schemaless.toml_document import TomlDocument
from pyxsd.schemaless.toml_values import NativeTomlValue
from pyxsd.schemaless.toml_xdm import _TomlScalar
from pyxsd.schemaless.tree import SchemalessElement
from pyxsd.schemaless.types import _PARSE_ERRORS, ScalarAdapter, TypePolicy, TypeRef
from pyxsd.validation import ValidationReport

if TYPE_CHECKING:
    from referencing.jsonschema import SchemaRegistry

    from pyxsd.resource_policy import ResourcePolicy
    from pyxsd.schemaless.json_document import JsonDocument, _JsonSchemaInput
    from pyxsd.schemaless.json_schema import SchemaGuidance, _AppliedSchema
    from pyxsd.schemaless.nodes import _CompiledNodeMapping
    from pyxsd.schemaless.openapi import OpenApiMetadataWarning, RuleCallable

_XSI_NIL = f"{{{XSI_NS}}}nil"
_XMLNS_NS = "http://www.w3.org/2000/xmlns/"
_POINTER_BAD_ESCAPE = re.compile(r"~(?:[^01]|$)")
_Scalar = bool | int | float | Decimal | str
#: One scalar of either native data model: a JSON scalar, or a TOML scalar
#: including its temporal kinds.
_NativeScalar: TypeAlias = _Scalar | _TomlScalar
#: One value of either native data model the projector walks: a JSON value, or
#: a native TOML value with its temporal kinds.
_NativeValue: TypeAlias = NativeJsonValue | NativeTomlValue

#: ASCII characters XLink 1.0 section 5.4 percent-escapes. A namespace name is
#: a literal identifier, never an escaped ``xs:anyURI`` value, so these cannot
#: appear in one; legal non-ASCII IRI characters remain allowed.
_NS_FORBIDDEN_ASCII = frozenset(
    [chr(code) for code in range(0x20)]
    + [" ", "<", ">", '"', "{", "}", "|", "\\", "^", "`", "\x7f"]
)


@dataclass(frozen=True, slots=True)
class MappingRule:
    """One explicit override for an occurrence addressed by JSON Pointer.

    ``kind`` overrides the default node kind. ``none`` inlines container
    children and drops scalar values with a warning. ``name`` and ``item_name``
    are local or Clark names; keys used as names must be local. ``namespace``
    qualifies a local ``name``; ``prefix`` supplies a lexical binding.

    Arrays wrap by default. Unwrapped arrays repeat the occurrence name
    unless ``item_name`` supplies a separate name. ``order`` lists object
    keys to emit first. By default null emits ``xsi:nil`` for elements and
    is omitted with a warning for attributes and text. ``type`` formats a
    scalar's lexical value without annotating the XML or changing the native
    data. The same rules project native JSON and native TOML.
    """

    name: str | None = None
    _: KW_ONLY
    kind: str | None = None
    namespace: str | None = None
    prefix: str | None = None
    array: str | None = None
    item_name: str | None = None
    null: str | None = None
    type: TypeRef | None = None
    order: Sequence[str] | None = None

    def __post_init__(self) -> None:
        for field_name in ("name", "namespace", "prefix", "item_name"):
            component = getattr(self, field_name)
            if component is not None and not isinstance(component, str):
                raise TypeError(f"a mapping rule {field_name} must be a string or None")
        order = self.order
        if order is None:
            return
        if not isinstance(order, Sequence) or isinstance(order, (str, bytes)):
            raise TypeError("mapping rule order must be a sequence of strings")
        if not all(isinstance(key, str) for key in order):
            raise TypeError("mapping rule order must be a sequence of strings")
        object.__setattr__(self, "order", tuple(order))


_DEFAULT_RULE = MappingRule()


@dataclass(frozen=True, slots=True)
class _ScalarLexical:
    """How one native data model spells its scalars for XML. Internal only.

    ``text`` returns the lexical text of a scalar that no rule type formats.
    ``typed`` parses one scalar for *adapter*, for the ``type`` of a rule or for
    schema format typing, and returns the value the adapter then formats; a
    rejected value raises :class:`~pyxsd.schemaless.errors.ScalarTypeError`
    naming its pointer. ``model`` is the data model's name in diagnostics, so a
    projection never reports a value as JSON when the document is TOML.
    """

    model: str
    text: Callable[[Any], str]
    typed: Callable[[str, str, ScalarAdapter, Any, bool], Any]


def _json_scalar_text(value: NativeJsonValue) -> str:
    """Return one native JSON scalar's JSON-compatible lexical text."""
    return value if isinstance(value, str) else encode_json(value)


def _json_typed_scalar(
    source: str, pointer: str, adapter: ScalarAdapter, value: Any, asserted: bool
) -> Any:
    """Parse one native JSON scalar; an asserted type keeps decimal exponents."""
    return _typed_scalar(source, pointer, adapter, value, asserted=asserted)


#: The projector's default: JSON lexical forms and JSON diagnostics.
_JSON_LEXICAL = _ScalarLexical("JSON", _json_scalar_text, _json_typed_scalar)


class XmlMapping:
    """A root name plus per-pointer projection rules.

    ``rules`` maps RFC 6901 JSON Pointers to :class:`MappingRule` values. A
    pointer that does not occur in a particular document is simply policy for a
    possible occurrence; it is not an error, so mapping factories can describe
    optional schema properties. Use :meth:`compact` to opt into scalar
    attributes. Rules are checked when their occurrences are projected,
    because only then are their XML paths known.
    """

    __slots__ = ("_default", "_derived", "_format_typing", "_guidance", "_root_name", "_rules")

    def __init__(
        self,
        root_name: str,
        *,
        default: str = "elements",
        rules: Mapping[str, MappingRule] | None = None,
    ) -> None:
        if not isinstance(root_name, str):
            raise TypeError("root_name must be a string")
        if default != "elements":
            raise ValueError(
                f"with the direct XmlMapping constructor only 'elements' is available; "
                f"got {default!r}. Use XmlMapping.compact() to opt in to compact projection"
            )
        root_path = f"/{root_name}[1]"
        _check_xml_name(root_name, "", root_path, None)

        checked: dict[str, MappingRule] = {}
        if rules is not None and not isinstance(rules, Mapping):
            raise TypeError("mapping rules must be a mapping from JSON Pointers to rules")
        for pointer, rule in (rules or {}).items():
            if not isinstance(pointer, str):
                raise TypeError("mapping rule pointers must be strings")
            problem = _pointer_problem(pointer)
            if problem:
                _fail(
                    "invalid-json-pointer",
                    f"invalid JSON Pointer {pointer!r}: {problem}",
                    pointer,
                    root_path,
                    None,
                )
            if not isinstance(rule, MappingRule):
                raise TypeError("mapping rule values must be MappingRule instances")
            checked[pointer] = rule

        self._root_name: str | None = root_name
        self._default = "elements"
        self._rules: Mapping[str, MappingRule] = MappingProxyType(checked)
        self._guidance: SchemaGuidance | None = None
        self._derived: RuleCallable | None = None
        self._format_typing = False

    @property
    def root_name(self) -> str | None:
        """The static root name, or None when OpenAPI selects it per instance."""
        return self._root_name

    @property
    def default(self) -> str:
        """The projection policy: ``"elements"`` or ``"compact"``."""
        return self._default

    @property
    def rules(self) -> Mapping[str, MappingRule]:
        """An immutable view of the JSON Pointer to rule policy."""
        return self._rules

    @classmethod
    def elements(
        cls, root_name: str, *, rules: Mapping[str, MappingRule] | None = None
    ) -> XmlMapping:
        """Return the conservative element-first mapping for *root_name*."""
        return cls(root_name, default="elements", rules=rules)

    @classmethod
    def compact(
        cls, root_name: str, *, rules: Mapping[str, MappingRule] | None = None
    ) -> XmlMapping:
        """Map scalar object properties to attributes unless overridden."""
        mapping = cls(root_name, rules=rules)
        mapping._default = "compact"
        return mapping

    @classmethod
    def from_json_schema(
        cls,
        schema: _JsonSchemaInput,
        *,
        root_name: str,
        rules: Mapping[str, MappingRule] | None = None,
        base_uri: str | None = None,
        reference_registry: SchemaRegistry | None = None,
        resource_policy: ResourcePolicy | None = None,
        format_assertion: bool = False,
        format_typing: bool = False,
    ) -> XmlMapping:
        """Compile Draft 2020-12 guidance for an element-first projection.

        The schema must validate the instance at projection time.
        ``format_assertion`` checks recognized formats during validation;
        ``format_typing`` independently formats compatible values through the
        mapped XSD SimpleTypes or canonical UUID and IP text. Explicit rules
        take precedence, rejected values keep the native spelling, and schema
        defaults are not applied.

        The guidance is evaluated against a
        :class:`~pyxsd.schemaless.json_document.JsonDocument`. A native TOML
        document rejects this mapping with the code ``json-projection-required``
        until it is projected to JSON explicitly.
        """
        from pyxsd.schemaless.json_schema import SchemaGuidance

        mapping = cls(root_name, rules=rules)
        mapping._guidance = SchemaGuidance.compile(
            schema,
            base_uri=base_uri,
            reference_registry=reference_registry,
            resource_policy=resource_policy,
            format_assertion=format_assertion,
        )
        mapping._format_typing = format_typing
        return mapping

    @classmethod
    def from_openapi(
        cls,
        schema_object: Mapping[str, object] | bool,
        *,
        root_name: str | None = None,
        rules: Mapping[str, MappingRule] | None = None,
        base_uri: str | None = None,
        reference_registry: SchemaRegistry | None = None,
        resource_policy: ResourcePolicy | None = None,
        dialect: str | None = None,
        format_assertion: bool = False,
        format_typing: bool = False,
    ) -> XmlMapping:
        """Compile an element-first mapping from an OpenAPI Schema Object.

        XML Objects on applicable schemas supply node kinds, names, namespaces,
        and array wrapping. ``root_name`` overrides the annotation's local
        name. If only an applicator supplies the root name, it is selected at
        projection time. Explicit rules override individual metadata fields.
        ``format_assertion`` checks recognized formats during validation;
        ``format_typing`` independently formats compatible values through the
        mapped XSD SimpleTypes unless an explicit rule provides a type, and
        rejected values keep the native spelling.

        The guidance is evaluated against a
        :class:`~pyxsd.schemaless.json_document.JsonDocument`. A native TOML
        document rejects this mapping with the code ``json-projection-required``
        until it is projected to JSON explicitly.
        """
        from pyxsd.schemaless.openapi import compile_openapi_mapping

        root_override = rules.get("") if isinstance(rules, Mapping) else None
        guidance, selected, rule_at = compile_openapi_mapping(
            schema_object,
            root_name=root_name,
            root_override=root_override if isinstance(root_override, MappingRule) else None,
            dialect=dialect,
            base_uri=base_uri,
            reference_registry=reference_registry,
            resource_policy=resource_policy,
            format_assertion=format_assertion,
        )
        # Reuse the direct constructor's rule checks without treating a dynamic
        # root name as a public constructor option.
        mapping = cls("_" if selected is None else selected, rules=rules)
        mapping._root_name = selected
        mapping._derived = rule_at
        mapping._guidance = guidance
        mapping._format_typing = format_typing
        return mapping

    def _rule_at(
        self,
        pointer: str,
        schema: _AppliedSchema | None,
        value: _NativeValue,
        source: str,
        xml_path: str,
        *,
        item_name: str | None = None,
        wrapper_item_name: str | None = None,
    ) -> tuple[MappingRule, tuple[OpenApiMetadataWarning, ...]]:
        """Return policy and nonfatal metadata warnings for one occurrence."""
        explicit = self._rules.get(pointer)
        if self._derived is None:
            return (_DEFAULT_RULE if explicit is None else explicit), ()
        assert schema is not None  # from_openapi always projects with a validated schema.
        # Derived rules are schema-guided, and only a JSON document reaches them.
        document = cast(NativeJsonValue, value)
        return self._derived(
            pointer, schema, document, explicit, item_name, wrapper_item_name, source, xml_path
        )


def _pointer_problem(pointer: str) -> str:
    """Return why *pointer* is not RFC 6901 syntax, or the empty string."""
    if pointer and not pointer.startswith("/"):
        return "must be empty or start with '/'"
    if any(_POINTER_BAD_ESCAPE.search(raw) for raw in pointer.split("/")[1:]):
        return "contains an invalid escape"
    return ""


def _split_name(name: str) -> tuple[str, str]:
    """Split a Clark expanded name into its namespace URI and local part."""
    if name.startswith("{"):
        uri, separator, local = name[1:].partition("}")
        if not separator:
            raise ValueError("expanded name is missing its closing '}'")
        return uri, local
    return "", name


def _is_xml_ncname(name: str) -> bool:
    """Return whether Expat accepts *name* as exactly one element name.

    Expat is the project's XML parser, so its name grammar is authoritative.
    The probe compares the received start-element name with the input, which
    rejects names that merely rearrange the synthesized document instead of
    naming its only element. Invalid UTF-8 encodings (for example an unpaired
    surrogate) are rejected by the same path.
    """
    if not name or ":" in name:
        return False
    seen: list[str] = []

    def start(received: str, attributes: dict[str, str]) -> None:
        seen.append(received)

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    try:
        parser.Parse(f"<{name}/>".encode(), True)
    except (expat.ExpatError, UnicodeEncodeError):
        return False
    return seen == [name]


def _is_xml_char(code: int) -> bool:
    """Whether *code* is an XML 1.0 ``Char``."""
    return (
        code in (0x9, 0xA, 0xD)
        or 0x20 <= code <= 0xD7FF
        or 0xE000 <= code <= 0xFFFD
        or 0x10000 <= code <= 0x10FFFF
    )


def _is_namespace_name(uri: str) -> bool:
    """Whether *uri* can be used literally as an element namespace name.

    A namespace name is compared literally, so ASCII characters that a URI
    reference must percent-encode cannot appear in it. Non-ASCII IRI
    characters are allowed when they are XML characters. Structural URI
    validation reuses the project's XSD ``anyURI`` discipline.
    """
    for character in uri:
        code = ord(character)
        if code <= 0x7F:
            if character in _NS_FORBIDDEN_ASCII:
                return False
        elif not _is_xml_char(code):
            return False
    from pyxsd.relaxng.uris import is_uri_reference

    return is_uri_reference(uri)


def _check_xml_name(name: str, pointer: str, xml_path: str, source: str | None) -> tuple[str, str]:
    """Reject an invalid explicit local or Clark expanded name; never repair it."""
    try:
        uri, local = _split_name(name)
    except ValueError:
        _fail(
            "invalid-xml-name",
            f"the XML name {name!r} is not valid",
            pointer,
            xml_path,
            source,
        )
    if uri and (uri == _XMLNS_NS or not _is_namespace_name(uri)):
        _fail(
            "invalid-xml-name",
            f"the XML name {name!r} has an unusable namespace name {uri!r}",
            pointer,
            xml_path,
            source,
        )
    if not _is_xml_ncname(local):
        _fail(
            "invalid-xml-name",
            f"the XML name {name!r} is not valid",
            pointer,
            xml_path,
            source,
        )
    return uri, local


def _check_local_name(name: str, pointer: str, xml_path: str, source: str | None) -> None:
    """Reject a data-derived object key that is not a local XML name.

    Only explicit mapping names may be Clark expanded names. A native object
    key, whether a JSON member or a TOML table key, is data and not namespace
    policy, so `{urn:x}id` is an invalid key rather than a namespaced element.
    """
    if not _is_xml_ncname(name):
        _fail(
            "invalid-xml-name",
            f"the object member name {name!r} is not a valid local XML name",
            pointer,
            xml_path,
            source,
        )


def _check_xml_text(text: str, pointer: str, xml_path: str, source: str, *, model: str) -> None:
    """Reject a native string XML 1.0 cannot represent as character data.

    *model* names the native data model in the diagnostic.
    """
    for character in text:
        code = ord(character)
        if not _is_xml_char(code):
            marker = f"U+{code:04X}"
            _fail(
                "invalid-xml-text",
                f"the {model} string at pointer {pointer!r} contains {marker}, "
                "which XML 1.0 cannot represent",
                pointer,
                xml_path,
                source,
                character=marker,
            )


def _fail(
    code: str,
    message: str,
    pointer: str,
    xml_path: str,
    source: str | None,
    **details: object,
) -> NoReturn:
    """Raise one fatal mapping diagnostic with both addresses."""
    report = ValidationReport(diagnostics_complete=True)
    report.add_error(
        message,
        code=code,
        location=DataLocation(source, pointer),
        location_precision="exact",
        details={"json_pointer": pointer, "xml_path": xml_path, **details},
    )
    raise XmlMappingError(report)


@dataclass(slots=True)
class _Target:
    """An emitted element and the occurrence state shared by inlined children."""

    element: ET.Element
    path: str
    counts: dict[str, int] = field(default_factory=dict)
    origins: dict[str, set[str]] = field(default_factory=dict)

    def next_path(self, name: str, kind: str = "element") -> str:
        if kind == "attribute":
            return f"{self.path}/@{name}"
        return f"{self.path}/{name}[{self.counts.get(name, 0) + 1}]"


@dataclass(frozen=True, slots=True)
class _Name:
    """A candidate XML name plus whether it comes from policy or a native key."""

    value: str
    explicit: bool = True
    prefix: str | None = None


_ITEM = _Name("item")


@dataclass(frozen=True, slots=True)
class _FillTask:
    """Emit one value into an element that already exists."""

    target: _Target
    rule: MappingRule
    value: _NativeValue
    pointer: str


@dataclass(frozen=True, slots=True)
class _EmitTask:
    """One occurrence to place under *parent*, addressed by *pointer*."""

    parent: _Target
    default: _Name
    value: _NativeValue
    pointer: str
    origin: str
    item_name: str | None = None
    wrapper_item_name: str | None = None


_ProjectorTask: TypeAlias = _FillTask | _EmitTask


class _Projector:
    """Apply one immutable mapping, tracking XML and JSON Pointer addresses."""

    def __init__(
        self,
        mapping: XmlMapping,
        source: str,
        report: ValidationReport,
        schema: _AppliedSchema | None,
        # ``None`` keeps the JSON scalar forms, the default for every JSON document.
        lexical_forms: _ScalarLexical | None = None,
    ) -> None:
        self._mapping = mapping
        self._source = source
        self._report = report
        self._schema = schema
        self._lexical_forms = _JSON_LEXICAL if lexical_forms is None else lexical_forms
        self._bindings: dict[ET.Element, dict[str, str]] = {}
        self._name_prefixes: dict[ET.Element, dict[str | None, str]] = {}
        self._uses_xsi = False
        self._document_value: _NativeValue = None

    def build(self, value: _NativeValue) -> SchemalessElement:
        self._document_value = value
        rule, warnings = self._mapping._rule_at("", self._schema, value, self._source, "/")
        root_name = self._mapping.root_name if rule.name is None else rule.name
        if root_name is None:
            # A deferred name and an explicit non-element rule cannot form a root.
            self._invalid("the root must be a single element", "", "/")
        name, path = self._resolve_name(_Name(root_name), rule, "", None, "element")
        self._check_rule(rule, value, "element" if rule.kind is None else rule.kind, "", path)
        self._emit_metadata_warnings(warnings, "", path)
        if rule.kind not in (None, "element") or rule.array == "unwrapped":
            self._invalid("the root must be a single element", "", path)
        if value is None and rule.null == "omit":
            self._invalid("the root element cannot be omitted", "", path)
        if value is None:
            self._check_null_shape("", path)
        root = ET.Element(name.value)
        self._bind(root, name, "", path)
        self._fill(_Target(root, path), rule, value, "")
        projected = SchemalessElement.from_etree(root, namespaces=self._namespace_context(root))
        if self._name_prefixes:
            self._apply_name_prefixes(root, projected)
        return projected

    def _apply_name_prefixes(self, root: ET.Element, projected: SchemalessElement) -> None:
        # from_etree copies the projector's element-only tree in the same order.
        revision = projected.revision
        stack = [(root, projected)]
        while stack:
            source, node = stack.pop()
            if prefixes := self._name_prefixes.get(source):
                context = revision.context_for(node)
                revision._replace_context(node, replace(context, name_prefixes=prefixes))
            stack.extend(zip(source, node.children, strict=True))

    def _namespace_context(self, root: ET.Element) -> NamespaceContext | None:
        if self._uses_xsi:
            self._bindings.setdefault(root, {}).setdefault("xsi", XSI_NS)
        if not self._bindings:
            return None
        context = NamespaceContext()
        stack: list[tuple[ET.Element, dict[str, str]]] = [(root, {})]
        while stack:
            node, inherited = stack.pop()
            frame = {**inherited, **self._bindings.get(node, {})}
            if frame.get("") and not namespace_of(node.tag):
                frame[""] = ""
            context.record(node, frame)
            stack.extend((child, frame) for child in reversed(node))
        return context

    def _fill(self, target: _Target, rule: MappingRule, value: _NativeValue, pointer: str) -> None:
        """Emit *value* and its descendants without one Python frame per level.

        ``frames`` holds one member iterator per open container, so each level
        costs one stack entry instead of one call frame and a wide container
        never materializes all of its siblings. Each member task is taken in
        document order and its whole subtree is taken before the next member,
        which keeps element creation, text, attributes, and the first fatal
        diagnostic in exactly the recursive walk's order.
        """
        frames: list[Iterator[_ProjectorTask]] = [iter((_FillTask(target, rule, value, pointer),))]
        while frames:
            task = next(frames[-1], None)
            if task is None:
                frames.pop()
            elif isinstance(task, _FillTask):
                self._fill_step(task, frames)
            else:
                self._emit(task, frames)

    def _fill_step(self, task: _FillTask, frames: list[Iterator[_ProjectorTask]]) -> None:
        """Descend into one container, or spell one scalar or null."""
        target, rule, value = task.target, task.rule, task.value
        if isinstance(value, (dict, list)):
            # Only an emitted array property has a wrapper name to use as an
            # OpenAPI default. The XML document root does not name root items.
            wrapper_item_name = (
                _split_name(target.element.tag)[1]
                if task.pointer and isinstance(value, list) and self._mapping._derived is not None
                else None
            )
            frames.append(
                self._children(
                    target, rule, value, task.pointer, wrapper_item_name=wrapper_item_name
                )
            )
        elif value is None:
            if rule.null == "empty":
                self._warn_null("empty", "element", task.pointer, target.path)
                target.element.text = ""
            else:
                target.element.set(_XSI_NIL, "true")
                self._uses_xsi = True
        else:
            target.element.text = self._lexical(value, rule, task.pointer, target.path)

    def _check_null_shape(self, pointer: str, path: str) -> None:
        """Reject incompatible structural hints where the instance has no shape.

        Native non-null values already determine the element-first layout.
        Nullable type assertions can name an underlying shape, but neither
        null alone nor an unconstrained schema asserts one. Scalar types all
        share the same XML structure.
        """
        if self._schema is None or pointer in self._mapping.rules:
            return
        hints: list[set[str]] = []
        pointers: list[str] = []
        sources: list[str | None] = []
        for occurrence in self._schema.occurrences_at(pointer):
            if isinstance(occurrence.schema, bool):
                continue
            declared = occurrence.schema.get("type", ())
            types = (declared,) if isinstance(declared, str) else declared
            shapes = {
                kind if kind in ("object", "array") else "scalar"
                for kind in types
                if kind != "null"
            }
            if shapes:
                hints.append(shapes)
                pointers.append(occurrence.schema_pointer)
                sources.append(occurrence._schema_source)
        if hints and not set.intersection(*hints):
            _fail(
                "ambiguous-schema-mapping",
                "ambiguous JSON Schema shapes for null; supply an explicit rule at this pointer",
                pointer,
                path,
                self._source,
                schema_pointers=tuple(pointers),
                schema_sources=tuple(sources),
                schema_shapes=tuple(tuple(sorted(shapes)) for shapes in hints),
            )

    def _children(
        self,
        target: _Target,
        rule: MappingRule,
        # Read-only: either data model's narrowed container is accepted as is.
        value: Mapping[str, _NativeValue] | Sequence[_NativeValue],
        pointer: str,
        item_default: _Name = _ITEM,
        *,
        wrapper_item_name: str | None = None,
    ) -> Iterator[_EmitTask]:
        """Yield one occurrence task per member, in document order."""
        if isinstance(value, dict):
            if not value:
                self._warn_empty("object", pointer, target.path)
            # dict.fromkeys keeps each listed key at its first position.
            for key in dict.fromkeys((*(rule.order or ()), *value)):
                if key in value:
                    member_pointer = f"{pointer}/{escape_pointer_segment(key)}"
                    yield _EmitTask(
                        target,
                        _Name(key, explicit=False),
                        value[key],
                        member_pointer,
                        member_pointer,
                    )
            return

        item = item_default
        if rule.item_name is not None:
            item_path = target.next_path(rule.item_name)
            uri, local = _check_xml_name(rule.item_name, pointer, item_path, self._source)
            if rule.item_name.startswith("{"):
                item = _Name(clark(uri, local))
            else:
                item = _Name(
                    clark(namespace_of(item_default.value), local), prefix=item_default.prefix
                )
        if not value:
            self._warn_empty("array", pointer, target.path)
        for index, member in enumerate(value):
            yield _EmitTask(
                target,
                item,
                member,
                f"{pointer}/{index}",
                pointer,
                item_name=rule.item_name,
                wrapper_item_name=wrapper_item_name,
            )

    def _emit(self, task: _EmitTask, frames: list[Iterator[_ProjectorTask]]) -> None:
        """Place one occurrence, scheduling a container's members for later."""
        parent, value, pointer = task.parent, task.value, task.pointer
        rule, warnings = self._mapping._rule_at(
            pointer,
            self._schema,
            self._document_value,
            self._source,
            parent.path,
            item_name=task.item_name,
            wrapper_item_name=task.wrapper_item_name,
        )
        kind = rule.kind
        if kind is None:
            compact_property = self._mapping.default == "compact" and not task.default.explicit
            kind = (
                "attribute"
                if compact_property and not isinstance(value, (dict, list))
                else "element"
            )
        if kind in ("text", "none"):
            path = f"{parent.path}/text()" if kind == "text" else parent.path
        else:
            name, path = self._resolve_name(task.default, rule, pointer, parent, kind)
        self._check_rule(rule, value, kind, pointer, path)
        self._emit_metadata_warnings(warnings, pointer, path)
        if value is None:
            self._check_null_shape(pointer, path)

        if kind == "none":
            if isinstance(value, (dict, list)):
                frames.append(self._children(parent, rule, value, pointer))
            else:
                self._warn(
                    "unmapped-scalar",
                    f"the {self._lexical_forms.model} scalar has no XML node",
                    pointer,
                    path,
                )
            return
        if kind == "text":
            self._text(parent, rule, value, pointer, path)
            return
        if kind == "attribute":
            self._attribute(parent, name, rule, value, pointer, path)
            return
        if rule.array == "unwrapped" and isinstance(value, list):
            frames.append(self._children(parent, rule, value, pointer, item_default=name))
            return
        if value is None and rule.null == "omit":
            self._warn_null("omit", kind, pointer, path)
            return
        child = ET.SubElement(parent.element, name.value)
        parent.counts[name.value] = parent.counts.get(name.value, 0) + 1
        origins = parent.origins.setdefault(name.value, set())
        if origins and task.origin not in origins:
            self._warn(
                "repeated-element-name",
                f"distinct {self._lexical_forms.model} members project to sibling elements "
                "with the same name",
                pointer,
                path,
            )
        origins.add(task.origin)
        self._bind(child, name, pointer, path)
        frames.append(iter((_FillTask(_Target(child, path), rule, value, pointer),)))

    def _resolve_name(
        self, default: _Name, rule: MappingRule, pointer: str, parent: _Target | None, kind: str
    ) -> tuple[_Name, str]:
        name = default if rule.name is None else _Name(rule.name)
        original = name.value
        expanded = name.explicit and original.startswith("{")
        if not name.explicit:
            assert parent is not None  # Only object properties get names from data.
            _check_local_name(original, pointer, parent.next_path(original, kind), self._source)
        # Normalize the no-namespace Clark spelling before counting or comparing
        # names; the writer emits it identically to the local spelling.
        value = original.removeprefix("{}") if expanded else original
        if rule.namespace and not expanded:
            value = clark(rule.namespace, value)
        path = f"/{value}[1]" if parent is None else parent.next_path(value, kind)
        if name.explicit:
            uri, local = _check_xml_name(original, pointer, path, self._source)
        else:
            uri, local = "", original
        if rule.namespace is not None:
            if expanded and uri != rule.namespace:
                self._invalid("name and namespace specify different namespace names", pointer, path)
            uri = rule.namespace
            if uri and (uri == _XMLNS_NS or not _is_namespace_name(uri)):
                _fail(
                    "invalid-xml-name",
                    f"unusable namespace name {uri!r}",
                    pointer,
                    path,
                    self._source,
                )
        if kind == "attribute" and not uri and local == "xmlns":
            _fail(
                "invalid-xml-name", "xmlns cannot be a data attribute", pointer, path, self._source
            )
        prefix = rule.prefix if rule.prefix is not None else name.prefix
        if prefix is not None:
            if prefix == "xmlns" or (prefix and not _is_xml_ncname(prefix)):
                self._invalid(f"invalid namespace prefix {prefix!r}", pointer, path)
            if not uri or (prefix == "xml") != (uri == XML_NS):
                self._invalid(f"prefix {prefix!r} cannot bind namespace {uri!r}", pointer, path)
            if kind == "attribute" and not prefix:
                self._invalid("an attribute cannot use a default namespace binding", pointer, path)
        return _Name(clark(uri, local), prefix=prefix), path

    def _check_rule(
        self, rule: MappingRule, value: _NativeValue, kind: str, pointer: str, path: str
    ) -> None:
        if kind not in ("element", "attribute", "text", "none"):
            self._invalid(f"unsupported node kind {kind!r}", pointer, path)
        if rule.array not in (None, "wrapped", "unwrapped"):
            self._invalid(f"unsupported array policy {rule.array!r}", pointer, path)
        if rule.null not in (None, "omit", "empty", "nil"):
            self._invalid(f"unsupported null policy {rule.null!r}", pointer, path)
        if kind in ("text", "none") and any(
            option is not None for option in (rule.name, rule.namespace, rule.prefix)
        ):
            self._invalid(f"{kind!r} has no XML name or namespace binding", pointer, path)
        if kind == "none" and (
            rule.array == "wrapped" or rule.type is not None or rule.null is not None
        ):
            self._invalid("'none' cannot wrap, format or emit a value of its own", pointer, path)
        if kind in ("attribute", "text"):
            if isinstance(value, (dict, list)):
                self._invalid(f"{kind!r} requires a scalar value", pointer, path)
            if rule.null == "nil":
                self._invalid("only an element can carry xsi:nil", pointer, path)
            if rule.array is not None or rule.item_name is not None:
                self._invalid(f"{kind!r} cannot configure array items", pointer, path)
        if (rule.array is not None or rule.item_name is not None) and not (
            value is None or isinstance(value, list)
        ):
            self._invalid("array and item_name require an array", pointer, path)
        if rule.type is not None and isinstance(value, (dict, list)):
            self._invalid("type requires a scalar value", pointer, path)
        if rule.order is not None:
            if value is not None and not isinstance(value, dict):
                self._invalid("order requires an object", pointer, path)
            if len(set(rule.order)) != len(rule.order):
                self._invalid("order cannot list a property twice", pointer, path)

    def _bind(
        self, element: ET.Element, name: _Name, pointer: str, path: str, *, attribute: bool = False
    ) -> None:
        if name.prefix is None:
            return
        uri = namespace_of(name.value)
        assert uri is not None  # _resolve_name requires a namespace for every explicit prefix.
        bindings = self._bindings.setdefault(element, {})
        if bindings.setdefault(name.prefix, uri) != uri:
            self._invalid(
                f"prefix {name.prefix!r} has conflicting bindings on one element", pointer, path
            )
        key = name.value if attribute else None
        self._name_prefixes.setdefault(element, {})[key] = name.prefix

    def _lexical(self, value: _NativeScalar, rule: MappingRule, pointer: str, path: str) -> str:
        model = self._lexical_forms.model
        if isinstance(value, str):
            _check_xml_text(value, pointer, path, self._source, model=model)
        type_ref = rule.type
        if type_ref is None and self._mapping._format_typing:
            assert self._schema is not None  # Only schema-guided mappings opt in.
            schemas = (
                item.schema
                for item in self._schema.occurrences_at(pointer)
                if isinstance(item.schema, dict)
            )
            # Schema format typing projects JSON documents only.
            scalar = cast(_ScalarValue, value)
            type_ref = schema_format_adapter(schemas, scalar, lambda: _schema_scalar_text(scalar))
        if type_ref is None:
            return self._lexical_forms.text(value)
        try:
            adapter = TypePolicy.resolve(type_ref)
            lexical = adapter.format(
                self._lexical_forms.typed(self._source, pointer, adapter, value, rule.type is None)
            )
            if not isinstance(lexical, str):
                raise TypeError("the scalar formatter did not return a string")
        except (ScalarTypeError, *_PARSE_ERRORS):
            _fail(
                "invalid-mapping-type",
                "the rule could not format the scalar",
                pointer,
                path,
                self._source,
            )
        _check_xml_text(lexical, pointer, path, self._source, model=model)
        return lexical

    def _scalar_content(
        self, rule: MappingRule, value: _NativeValue, kind: str, pointer: str, path: str
    ) -> str | None:
        if value is None:
            policy = "empty" if rule.null == "empty" else "omit"
            self._warn_null(policy, kind, pointer, path)
            return "" if policy == "empty" else None
        assert not isinstance(value, (dict, list))  # _check_rule requires a scalar.
        return self._lexical(value, rule, pointer, path)

    def _attribute(
        self,
        parent: _Target,
        name: _Name,
        rule: MappingRule,
        value: _NativeValue,
        pointer: str,
        path: str,
    ) -> None:
        lexical = self._scalar_content(rule, value, "attribute", pointer, path)
        if lexical is None:
            return
        if name.value in parent.element.attrib:
            _fail(
                "duplicate-attribute",
                "two values map to one attribute",
                pointer,
                path,
                self._source,
            )
        self._bind(parent.element, name, pointer, path, attribute=True)
        parent.element.set(name.value, lexical)

    def _text(
        self, parent: _Target, rule: MappingRule, value: _NativeValue, pointer: str, path: str
    ) -> None:
        lexical = self._scalar_content(rule, value, "text", pointer, path)
        if lexical is None:
            return
        node = parent.element
        slot = node[-1].tail if len(node) else node.text
        if slot is not None:
            _fail("ambiguous-text", "adjacent text values would merge", pointer, path, self._source)
        if len(node):
            node[-1].tail = lexical
        else:
            node.text = lexical

    def _invalid(self, message: str, pointer: str, path: str) -> NoReturn:
        _fail("invalid-mapping-rule", message, pointer, path, self._source)

    def _warn_null(self, policy: str, kind: str, pointer: str, path: str) -> None:
        if policy == "empty":
            code = "null-emptied"
            message = f"null projects as empty {kind} content and is not distinguishable from empty content"
        else:
            code = "null-attribute-omitted" if kind == "attribute" else "null-omitted"
            message = f"omitted null {kind} is not distinguishable from a missing value"
        self._warn(code, message, pointer, path)

    def _warn_empty(self, kind: str, pointer: str, path: str) -> None:
        self._warn(
            f"empty-{kind}",
            f"an empty {self._lexical_forms.model} {kind} has no XML children, "
            "so the container kind is not recoverable",
            pointer,
            path,
            json_kind=kind,
        )

    def _emit_metadata_warnings(
        self, warnings: tuple[OpenApiMetadataWarning, ...], pointer: str, path: str
    ) -> None:
        for warning in warnings:
            self._warn(
                "openapi-metadata-unresolved",
                warning.message,
                pointer,
                path,
                schema_pointers=warning.schema_pointers,
                constructs=warning.constructs,
            )

    def _warn(self, code: str, message: str, pointer: str, path: str, **details: object) -> None:
        self._report.add_warning(
            message,
            code=code,
            location=DataLocation(self._source, pointer),
            location_precision="exact",
            details={
                "json_pointer": pointer,
                "xml_path": path,
                **details,
            },
        )


def _project_document(
    document: JsonDocument | TomlDocument,
    mapping: XmlMapping,
    *,
    node_mapping: NodeMapping | None,
) -> SchemalessDocument:
    """Build one fresh XML document from a native value and its mapping."""
    if node_mapping is not None and not isinstance(node_mapping, NodeMapping):
        raise TypeError("node_mapping must be a NodeMapping or None")
    applied = None
    lexical_forms: _ScalarLexical | None = None
    if isinstance(document, TomlDocument):
        # JSON Schema and OpenAPI guidance is evaluated against a JSON document
        # and its schema evidence. A TOML table has neither, so no projection
        # may pretend that the guidance evaluated it.
        if mapping._guidance is not None:
            _fail(
                "json-projection-required",
                "the XmlMapping carries JSON Schema or OpenAPI guidance, which is evaluated "
                "against a JSON document; call TomlDocument.to_json_document() first and "
                "project that JSON document",
                "",
                "/",
                document.source,
            )
        lexical_forms = document._xml_lexical()
    elif mapping._guidance is not None:
        applied = document._applied_schema
        if applied is None or not mapping._guidance._matches(applied.guidance):
            validation, applied = mapping._guidance._evaluate(
                document._value, source=document.source
            )
            if applied is None:
                raise XmlMappingError(validation)
    report = ValidationReport(diagnostics_complete=True)
    root = _Projector(mapping, document.source, report, applied, lexical_forms).build(
        document._value
    )
    compiled: _CompiledNodeMapping | None = None
    if node_mapping is not None:
        compiled = node_mapping._compiled
        if compiled.rules:
            root = compiled.apply(root)
        if compiled.pins:
            root.revision._set_types(TypePolicy.lexical()._with_default_pins(compiled.pins))
    return SchemalessDocument._from_caller_tree(root, report, node_mapping=compiled)


__all__ = ["MappingRule", "XmlMapping"]
