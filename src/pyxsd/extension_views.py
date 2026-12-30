"""Exact XML and native data occurrence views and portable lexical reads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from functools import wraps
from sys import modules as _sys_modules
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pyxsd._extension_selection import (
    ExtensionSelector,
    ExtensionSnapshot,
    _diagnostic,
    _winning_mixins,
)
from pyxsd._lexical import LexicalElement
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation, IssueLocation, PathStep
from pyxsd.namespaces import local_name
from pyxsd.operations import ExtensionInventory, _class_dict, _member_inventory, _mro
from pyxsd.xsi import xsi_attr_key

if TYPE_CHECKING:
    from pyxsd.document import Document
    from pyxsd.extensions import Extensions
    from pyxsd.schemaless.json_document import JsonDocument
    from pyxsd.schemaless.toml_document import TomlDocument
    from pyxsd.schemaless.tree import _XmlPath
    from pyxsd.schemaless.yaml_document import YamlDocument

__all__ = ["AppliedSchema", "NativeLocation", "NativeView", "XmlView", "lexical_attribute"]


class XmlView:
    """A read-only receiver for an exact XML occurrence.

    Use :meth:`~pyxsd.Document.view_at` to obtain a view. Registered view
    methods run on this receiver; direct methods belong to :attr:`node`.
    Reading the view or calling a previously obtained view method raises
    :class:`~pyxsd.PyXSDError` if the selected node has been replaced or
    moved, or if the underlying lexical revision has since become dirty.
    Take a fresh view after editing the tree.
    """

    __slots__ = ("_document", "_location", "_node", "_revision", "_root")

    _document: Document
    _location: IssueLocation
    _node: Any
    _revision: tuple[int, bool] | None
    _root: Any

    def __init__(self, document: Document, location: IssueLocation, node: Any) -> None:
        object.__setattr__(self, "_document", document)
        object.__setattr__(self, "_location", location)
        object.__setattr__(self, "_node", node)
        object.__setattr__(self, "_revision", _lexical_revision(node))
        object.__setattr__(self, "_root", document.root)

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_"):
            return object.__getattribute__(self, name)
        self._check_current()
        value = object.__getattribute__(self, name)
        if name in _VIEW_ACCESSORS or not callable(value):
            return value

        @wraps(value)
        def call(*args: Any, **kwargs: Any) -> Any:
            self._check_current()
            return value(*args, **kwargs)

        return call

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("XML views are read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("XML views are read-only")

    def _check_current(self) -> None:
        from pyxsd.schemaless.tree import _XmlPath

        path = _XmlPath(tuple((step.name, step.index) for step in self._location.path))
        if (
            self._document.root is not self._root
            or _lexical_revision(self._node) != self._revision
            or next(_elements(self._document, path), (None, ()))[0] is not self._node
        ):
            raise PyXSDError(f"stale XML view at {_address(self._location.path)}; look it up again")

    @property
    def document(self) -> Document:
        """The document that owns the current occurrence."""
        return self._document

    @property
    def location(self) -> IssueLocation:
        """The current element address, including all one-based sibling indices."""
        return self._location

    @property
    def node(self) -> Any:
        """The bound element at this occurrence, with its own methods and setters."""
        return self._node

    @property
    def name(self) -> str:
        """The expanded element name, in Clark notation when qualified."""
        return self._location.path[-1].name

    @property
    def children(self) -> tuple[XmlView, ...]:
        """Exact child element views in document order."""
        children = []
        counts: dict[str, int] = {}
        for child in _children(self._node):
            name = _name(self._document, child)
            counts[name] = counts.get(name, 0) + 1
            path = (*self._location.path, PathStep(name, counts[name]))
            children.append(_new_view(self._document, child, path))
        return tuple(children)

    @property
    def text(self) -> str | None:
        """The bound leading character data, or ``None`` when absent.

        Text after a child is available on that child's :attr:`tail`.
        """
        pieces = self._node._value_
        return None if pieces is None else "".join(pieces)

    @property
    def tail(self) -> str | None:
        """The bound character data immediately following this element, if any."""
        return getattr(self._node, "_tail_", None)


_VIEW_ACCESSORS = frozenset(
    name for name, value in vars(XmlView).items() if isinstance(value, property)
)
_VIEW_SPECIAL_METHODS = {
    "__class__",
    "__del__",
    "__delattr__",
    "__getattr__",
    "__getattribute__",
    "__init__",
    "__new__",
    "__setattr__",
}
_VIEW_PROTECTED = (
    frozenset(name for name in vars(XmlView) if not name.startswith("__")) | _VIEW_SPECIAL_METHODS
)


def _check_xml_view_mixin(mixin: type, binding: str, selector: str) -> None:
    for owner in _mro(mixin)[:-1]:
        if names := _VIEW_PROTECTED.intersection(_class_dict(owner)):
            raise PyXSDError(
                _diagnostic(
                    binding, "register", selector, f"protected XML view names: {sorted(names)}"
                )
            )


def lexical_attribute(receiver: object, name: str) -> str | None:
    """Read an attribute's stored XML spelling by expanded *name*.

    Accepts an XSD, RELAX NG or schemaless XML element, or an :class:`XmlView`.
    Returns ``None`` for an absent attribute and ``""`` for a present empty
    one. On XSD, this reads the lexical attribute store on complex and
    simple-typed elements and
    excludes unapplied lexical values such as a schema default on an absent
    attribute.

    :raises TypeError: If *receiver* is not a supported XML receiver.
    :raises ~pyxsd.PyXSDError: If the view is stale or lexical evidence is unavailable.
    """
    node = cast(object, receiver.node) if isinstance(receiver, XmlView) else receiver
    attributes: object = None
    schema_base_module = _sys_modules.get("pyxsd.schema_base")
    datatype = getattr(_sys_modules.get("pyxsd.xsd_data_types"), "XsdDataType", ())
    if isinstance(node, LexicalElement):
        attributes = node._attribs_
        key = name
    elif (schema_base_module is not None and isinstance(node, schema_base_module.SchemaBase)) or (
        isinstance(node, datatype) and hasattr(node, "_name_")
    ):
        attributes = getattr(node, "_attribs_", None)
        key = name
        if isinstance(attributes, Mapping) and name not in attributes:
            key = xsi_attr_key(name)
    else:
        raise TypeError("lexical_attribute requires a bound XML element or view")
    if isinstance(attributes, Mapping):
        value = attributes.get(key, _MISSING)
        if value is _MISSING:
            return None
        if type(value) is str:
            return value
    raise PyXSDError(f"lexical attribute evidence is unavailable for {name!r}")


_MISSING = object()


def _lexical_revision(node: Any) -> tuple[int, bool] | None:
    if not isinstance(node, LexicalElement):
        return None
    revision = node.revision
    return revision.revision_id, revision.dirty


def _is_comment(node: Any) -> bool:
    # Bound transform trees can carry internal comment placeholders whose
    # public fields mimic an element; they are not addressable XML elements.
    cls = type(node)
    return (
        getattr(node, "_name_", None) == "_comment_"
        and cls.__name__ == "ElemObjClass"
        and cls.__module__ == "pyxsd.transforms.transform"
    )


def _name(document: Document, node: Any) -> str:
    name: str = node._name_
    # Legacy XSD binding can store the local part. The original occurrence
    # records the expanded name even for an already-bound node that moved.
    if document._provenance is not None:
        location = document._provenance.bound_location(node)
        if location is not None:
            original = location.path[-1].name
            if name == local_name(original):
                return original
    return name


def _children(node: Any) -> Iterable[Any]:
    return (child for child in node._children_ if not _is_comment(child))


def _elements(document: Document, path: _XmlPath) -> Iterator[tuple[Any, tuple[PathStep, ...]]]:
    if document.root is not None:
        yield from path.elements(document.root, lambda node: _name(document, node), _children)


def _address(path: tuple[PathStep, ...]) -> str:
    return "".join(f"/{step.name}[{step.index}]" for step in path)


def _xml_location(document: Document, node: Any, path: tuple[PathStep, ...]) -> IssueLocation:
    provenance = document._provenance
    recorded = node.source_location if isinstance(node, LexicalElement) else None
    if recorded is not None and recorded.path == path:
        return replace(recorded, _owner=document._location_token())
    source = (
        recorded.source
        if recorded is not None
        else (None if provenance is None else provenance.source)
    )
    return IssueLocation(source, path, _owner=document._location_token())


def _new_view(document: Document, node: Any, path: tuple[PathStep, ...]) -> XmlView:
    location = _xml_location(document, node, path)
    selection = document._xml_extensions
    cls = XmlView if selection is None else selection.class_for(path)
    return cls(document, location, node)


def _element_selection(address: str) -> _XmlPath:
    from pyxsd.schemaless.tree import _XmlPath

    path = _XmlPath.parse(address)
    if path.attribute is not None:
        raise ValueError(f"invalid XML element address {address!r}: attributes are not elements")
    return path


def _view_at(document: Document, address: str) -> XmlView:
    matches = _elements(document, _element_selection(address))
    match = next(matches, None)
    if match is None:
        raise KeyError(f"no element at XML address {address!r}")
    if next(matches, None) is not None:
        raise ValueError(f"ambiguous XML element address {address!r}; supply occurrence indices")
    node, exact_path = match
    return _new_view(document, node, exact_path)


_EMPTY_INVENTORY = ExtensionInventory((), (), ())


def _methods_at(document: Document, address: str) -> ExtensionInventory:
    return _xml_inventory_at(_view_at(document, address))


def _xml_inventory_at(view: XmlView) -> ExtensionInventory:
    from pyxsd.extension_policy import _DEFAULT
    from pyxsd.extension_validation import _extension_inventory

    document = view._document
    selection = document._xml_extensions
    if selection is None:
        return _EMPTY_INVENTORY
    node = view._node
    direct = (
        selection.direct_matches_for(node)
        if selection.snapshot.binding == "xml"
        else selection.direct_matches(type(node))
    )
    viewed = selection.matches(view._location.path)
    inventory = _member_inventory(
        selection.snapshot.registrations,
        (
            (_mro(type(node)), direct),
            (_mro(type(view)), viewed),
        ),
    )
    # RELAX NG can apply a declared direct selector through an occurrence
    # view. Apply its actual access form before checking operation policy.
    fallback = {index for index in viewed if inventory.selectors[index].receiver == "direct"}
    if fallback:
        selectors = tuple(
            replace(selector, receiver="view") if index in fallback else selector
            for index, selector in enumerate(inventory.selectors)
        )
        inventory = replace(
            inventory,
            selectors=selectors,
            members=tuple(
                replace(item, selector=selectors[item.registration]) for item in inventory.members
            ),
            operations=tuple(
                replace(item, selector=selectors[item.registration])
                for item in inventory.operations
            ),
        )
    return _extension_inventory(
        inventory,
        selection.snapshot,
        getattr(document, "_extension_policy", _DEFAULT),
        (*direct, *viewed),
    )


class _XmlViewSelection:
    """Occurrence selectors and view classes owned by one frozen selection."""

    def __init__(
        self, snapshot: ExtensionSnapshot, direct_matches: Callable[[type], tuple[int, ...]]
    ) -> None:
        from pyxsd.schemaless.tree import _XmlPath

        self.snapshot = snapshot
        self.direct_matches = direct_matches
        self._paths = tuple(
            (index, _XmlPath.parse(cast(str, entry.selector.arguments[0])))
            for index, entry in enumerate(snapshot.registrations)
            if entry.selector.kind == "for_occurrence"
        )
        self._classes: dict[tuple[int, ...], type[XmlView]] = {}

    def validate_required(self, document: Document) -> None:
        for index, path in self._paths:
            selector = self.snapshot.registrations[index].selector
            if selector.required and next(_elements(document, path), None) is None:
                raise PyXSDError(
                    _diagnostic(
                        self.snapshot.binding,
                        "load",
                        selector._label(),
                        "no required occurrence matched",
                    )
                )

    def matches(self, path: tuple[PathStep, ...]) -> tuple[int, ...]:
        return tuple(index for index, selector in self._paths if selector.matches(path, None))

    def class_for(self, path: tuple[PathStep, ...]) -> type[XmlView]:
        return _occurrence_view_class(
            "XmlOccurrenceView", XmlView, self.snapshot, self.matches(path), self._classes
        )


_View = TypeVar("_View")


def _occurrence_view_class(
    name: str,
    base: type[_View],
    snapshot: ExtensionSnapshot,
    indices: tuple[int, ...],
    cache: dict[tuple[int, ...], type[_View]],
) -> type[_View]:
    if not indices:
        return base
    entries = snapshot.registrations
    mixins = _winning_mixins(entries[index] for index in reversed(indices))
    key = tuple(map(id, mixins))
    if key not in cache:
        try:
            cls = type(name, (*mixins, base), {"__slots__": ()})
        except TypeError as exc:
            selectors = ", ".join(entries[index].selector._label() for index in indices)
            reason = " ".join(str(exc).split())
            raise PyXSDError(_diagnostic(snapshot.binding, "load", selectors, reason)) from exc
        return cache.setdefault(key, cls)
    return cache[key]


@dataclass(frozen=True)
class NativeLocation(DataLocation):
    """An exact RFC 6901 occurrence in a native JSON, TOML, or YAML document.

    ``document_index`` is the zero-based YAML stream member index (also ``0``
    for single-document YAML) and ``None`` for JSON and TOML. The empty
    ``pointer`` identifies the whole value of that member or document.
    """

    document_index: int | None = None


@dataclass(frozen=True, slots=True)
class AppliedSchema:
    """The exact address of a schema applied to a JSON occurrence.

    ``resource`` is the resolved, fragment-free resource identifier (``None``
    for an anonymous root). ``schema_pointer`` is an RFC 6901 pointer relative
    to that resource's root.
    """

    resource: str | None
    schema_pointer: str


class NativeView:
    """A read-only receiver for the exact occurrence selected by ``view_at``.

    Methods are attached to the address, even if another address reaches an
    equal value or the same YAML alias target. :meth:`value` reads the data
    through its owning document and returns independent copies of containers.
    """

    __slots__ = ("_document", "_location")

    _document: JsonDocument | TomlDocument | YamlDocument
    _location: NativeLocation

    def __init__(
        self, document: JsonDocument | TomlDocument | YamlDocument, location: NativeLocation
    ) -> None:
        object.__setattr__(self, "_document", document)
        object.__setattr__(self, "_location", location)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("native views are read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("native views are read-only")

    @property
    def document(self) -> JsonDocument | TomlDocument | YamlDocument:
        """The native document that owns this occurrence."""
        return self._document

    @property
    def location(self) -> NativeLocation:
        """The source and exact occurrence address, including YAML member index."""
        return self._location

    @property
    def pointer(self) -> str:
        """The exact RFC 6901 pointer relative to this document's root."""
        return self._location.pointer

    @property
    def applied_schemas(self) -> tuple[AppliedSchema, ...]:
        """Return distinct JSON Schema applications in guidance order.

        Invalid JSON, unavailable or incomplete guidance, and non-JSON views
        yield an empty tuple. See :attr:`schema_coverage_complete` to tell an
        incomplete result from a definite absence of applications.
        """
        return self._schema_evidence()[0]

    @property
    def schema_coverage_complete(self) -> bool:
        """Whether application guidance for this exact JSON pointer is complete."""
        return self._schema_evidence()[1]

    def _schema_evidence(self) -> tuple[tuple[AppliedSchema, ...], bool]:
        from pyxsd.schemaless.json_document import JsonDocument

        if isinstance(self._document, JsonDocument):
            return self._document._schema_applications_at(self.pointer)
        return (), False

    def value(self, *, typed: bool = False) -> Any:
        """Read the native value or apply the owning JSON or TOML type policy.

        YAML has no typed reads; passing ``typed=True`` for it raises
        :exc:`TypeError`. JSON and TOML use their current policies and propagate
        scalar errors from their ``value_at`` methods.
        """
        if not typed:
            return self._document.value_at(self.pointer)

        from pyxsd.schemaless.yaml_document import YamlDocument

        if isinstance(self._document, YamlDocument):
            raise TypeError("YAML views do not support typed reads")
        return self._document.value_at(self.pointer, typed=True)


_NATIVE_VIEW_PROTECTED = (
    frozenset(name for name in vars(NativeView) if not name.startswith("__"))
    | _VIEW_SPECIAL_METHODS
)


class _NativeViewSelection:
    """Pointer and schema selectors and a class cache for one frozen selection."""

    def __init__(self, snapshot: ExtensionSnapshot) -> None:
        self.snapshot = snapshot
        self._classes: dict[tuple[int, ...], type[NativeView]] = {}
        self._required: dict[str, ExtensionSelector] = {}
        self._required_schemas: dict[AppliedSchema, ExtensionSelector] = {}
        pointers: dict[str, list[int]] = {}
        schemas: dict[AppliedSchema, list[int]] = {}
        for index, entry in enumerate(snapshot.registrations):
            selector = entry.selector
            for owner in _mro(entry.mixin)[:-1]:
                if names := _NATIVE_VIEW_PROTECTED.intersection(_class_dict(owner)):
                    raise PyXSDError(
                        _diagnostic(
                            snapshot.binding,
                            "load",
                            selector._label(),
                            f"protected native view names: {sorted(names)}",
                        )
                    )
            if selector.kind == "for_pointer":
                pointer = cast(str, selector.arguments[0])
                pointers.setdefault(pointer, []).append(index)
                if selector.required:
                    self._required.setdefault(pointer, selector)
            else:
                resource, pointer = cast(tuple[str | None, str], selector.arguments)
                application = AppliedSchema(resource, pointer)
                schemas.setdefault(application, []).append(index)
                if selector.required:
                    self._required_schemas.setdefault(application, selector)
        self._pointers = {pointer: tuple(indices) for pointer, indices in pointers.items()}
        self._schemas = {application: tuple(indices) for application, indices in schemas.items()}

    def validate_required(self, select: Callable[[str], object]) -> None:
        for pointer, selector in self._required.items():
            try:
                select(pointer)
            except ValueError as exc:
                raise PyXSDError(
                    _diagnostic(
                        self.snapshot.binding,
                        "load",
                        selector._label(),
                        "no required occurrence matched",
                    )
                ) from exc

    def validate_required_schemas(self, document: JsonDocument) -> None:
        if not self._required_schemas:
            return
        missing, complete = document._missing_schema_applications(set(self._required_schemas))
        for application, selector in self._required_schemas.items():
            if application in missing:
                reason = (
                    "no required occurrence matched"
                    if complete
                    else "JSON Schema application coverage is incomplete; required match unproven"
                )
                raise PyXSDError(_diagnostic("json", "load", selector._label(), reason))

    def matches(
        self, document: JsonDocument | TomlDocument | YamlDocument, pointer: str
    ) -> tuple[int, ...]:
        pointers = self._pointers.get(pointer, ())
        if not self._schemas:
            return pointers
        applications, _ = cast("JsonDocument", document)._schema_applications_at(pointer)
        return tuple(
            sorted((*pointers, *(i for item in applications for i in self._schemas.get(item, ()))))
        )

    def class_for(
        self, document: JsonDocument | TomlDocument | YamlDocument, pointer: str
    ) -> type[NativeView]:
        return _occurrence_view_class(
            "NativeOccurrenceView",
            NativeView,
            self.snapshot,
            self.matches(document, pointer),
            self._classes,
        )


def _snapshot_native_extensions(
    extensions: Extensions | None, binding: str
) -> _NativeViewSelection | None:
    if extensions is None:
        return None
    from pyxsd.extensions import Extensions

    if not isinstance(extensions, Extensions):
        raise TypeError("extensions must be an Extensions value or None")
    return _NativeViewSelection(extensions.snapshot(binding))


def _attach_native_extensions(
    document: JsonDocument | TomlDocument | YamlDocument,
    selection: _NativeViewSelection | None,
) -> None:
    if selection is not None:
        selection.validate_required(document._select)
    document._native_extensions = selection


def _native_view_at(
    document: JsonDocument | TomlDocument | YamlDocument,
    pointer: str,
    *,
    document_index: int | None = None,
) -> NativeView:
    document._select(pointer)
    selection = document._native_extensions
    cls = NativeView if selection is None else selection.class_for(document, pointer)
    return cls(document, _native_location(document, pointer, document_index=document_index))


def _native_location(
    document: JsonDocument | TomlDocument | YamlDocument,
    pointer: str,
    *,
    document_index: int | None,
) -> NativeLocation:
    return NativeLocation(
        document.source, pointer, document_index=document_index, _owner=document._location_token()
    )


def _native_methods_at(
    document: JsonDocument | TomlDocument | YamlDocument, pointer: str
) -> ExtensionInventory:
    return _native_inventory_at(document.view_at(pointer))


def _native_inventory_at(view: NativeView) -> ExtensionInventory:
    from pyxsd.extension_validation import _extension_inventory

    document = view.document
    selection = document._native_extensions
    if selection is None:
        return _EMPTY_INVENTORY
    indices = selection.matches(document, view.pointer)
    inventory = _member_inventory(
        selection.snapshot.registrations,
        ((_mro(type(view)), indices),),
    )
    return _extension_inventory(inventory, selection.snapshot, document._extension_policy, indices)
