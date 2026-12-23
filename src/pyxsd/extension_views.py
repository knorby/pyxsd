"""Exact XML occurrence views and portable lexical reads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

from pyxsd._extension_selection import ExtensionSnapshot, _diagnostic, _winning_mixins
from pyxsd._lexical import LexicalElement
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.namespaces import local_name
from pyxsd.operations import ExtensionInventory, _class_dict, _member_inventory, _mro
from pyxsd.schemaless.tree import _XmlPath
from pyxsd.xsi import xsi_attr_key

if TYPE_CHECKING:
    from pyxsd.document import Document

__all__ = ["XmlView", "lexical_attribute"]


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
_VIEW_PROTECTED = frozenset(name for name in vars(XmlView) if not name.startswith("__")) | {
    "__class__",
    "__del__",
    "__delattr__",
    "__getattr__",
    "__getattribute__",
    "__init__",
    "__new__",
    "__setattr__",
}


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
    one. On XSD, this reads the bound tree's lexical attribute store and
    excludes unapplied lexical values such as a schema default on an absent
    attribute.

    :raises TypeError: If *receiver* is not a supported XML receiver.
    :raises ~pyxsd.PyXSDError: If the view is stale or lexical evidence is unavailable.
    """
    from pyxsd.schema_base import SchemaBase

    node = cast(object, receiver.node) if isinstance(receiver, XmlView) else receiver
    attributes: object = None
    if isinstance(node, LexicalElement):
        attributes = node._attribs_
        key = name
    elif isinstance(node, SchemaBase):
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
    return path.elements(document.root, lambda node: _name(document, node), _children)


def _address(path: tuple[PathStep, ...]) -> str:
    return "".join(f"/{step.name}[{step.index}]" for step in path)


def _new_view(document: Document, node: Any, path: tuple[PathStep, ...]) -> XmlView:
    provenance = document._provenance
    source = None
    if isinstance(node, LexicalElement):
        recorded = node.source_location
        if recorded is not None:
            source = recorded.source
    elif provenance is not None:
        source = provenance.source
    location = IssueLocation(source, path)
    selection = document._xml_extensions
    cls = XmlView if selection is None else selection.class_for(path)
    return cls(document, location, node)


def _view_at(document: Document, address: str) -> XmlView:
    path = _XmlPath.parse(address)
    if path.attribute is not None:
        raise ValueError(f"invalid XML element address {address!r}: attributes are not elements")
    matches = _elements(document, path)
    match = next(matches, None)
    if match is None:
        raise KeyError(f"no element at XML address {address!r}")
    if next(matches, None) is not None:
        raise ValueError(f"ambiguous XML element address {address!r}; supply occurrence indices")
    node, exact_path = match
    return _new_view(document, node, exact_path)


_EMPTY_INVENTORY = ExtensionInventory((), (), ())


def _methods_at(document: Document, address: str) -> ExtensionInventory:
    view = _view_at(document, address)
    selection = document._xml_extensions
    if selection is None:
        return _EMPTY_INVENTORY
    node = view.node
    return _member_inventory(
        selection.snapshot.registrations,
        (
            (_mro(type(node)), selection.direct_matches(type(node))),
            (_mro(type(view)), selection.matches(view.location.path)),
        ),
    )


class _XmlViewSelection:
    """Occurrence selectors and view classes owned by one frozen selection."""

    def __init__(
        self, snapshot: ExtensionSnapshot, direct_matches: Callable[[type], tuple[int, ...]]
    ) -> None:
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
        entries = self.snapshot.registrations
        indices = self.matches(path)
        if not indices:
            return XmlView
        mixins = _winning_mixins(entries[index] for index in reversed(indices))
        key = tuple(map(id, mixins))
        if key not in self._classes:
            try:
                cls = type("XmlOccurrenceView", (*mixins, XmlView), {"__slots__": ()})
            except TypeError as exc:
                selectors = ", ".join(entries[index].selector._label() for index in indices)
                reason = " ".join(str(exc).split())
                raise PyXSDError(
                    _diagnostic(self.snapshot.binding, "load", selectors, reason)
                ) from exc
            return self._classes.setdefault(key, cast("type[XmlView]", cls))
        return self._classes[key]
