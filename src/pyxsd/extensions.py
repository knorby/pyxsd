"""Register mixins for bound types, nodes and occurrence views."""

from collections.abc import Callable, Iterable
from dataclasses import replace as _replace
from typing import Any
from weakref import WeakKeyDictionary, ref

from pyxsd._extension_selection import (
    ExtensionRegistration,
    ExtensionSelector,
    ExtensionSnapshot,
    _diagnostic,
    _element_name,
    _element_path,
    _pointer,
    _winning_mixins,
)
from pyxsd.exceptions import PyXSDError
from pyxsd.extension_policy import ExtensionPolicy, _id_component
from pyxsd.extension_validation import _make_rule, _mixin_rules, _Rule
from pyxsd.namespaces import clark, local_name, local_part, namespace_of
from pyxsd.operations import ExtensionInventory, _class_dict, _inventory, _is_operation, _mro
from pyxsd.schema_context import active_report
from pyxsd.validation import IssueSeverity, ValidationIssue, report_or_log

__all__ = [
    "ExtensionRegistration",
    "ExtensionSelector",
    "ExtensionSnapshot",
    "Extensions",
    "run_validation_hooks",
]

#: The ER class names that are type declarations, inline or global.
_TYPE_NAMES = ("SimpleType", "ComplexType")

_PathCache = WeakKeyDictionary[Any, dict[str, Callable[[Any], bool]]]
_KEYWORD_SELECTOR_ARGS = {
    "for_element": ("fallback",),
    "for_kind": ("derived_from",),
    "for_node": ("path", "predicate"),
}
_VIEW_SELECTORS = ("for_occurrence", "for_pointer", "for_schema")


def _local_spelling(name: str) -> str:
    """The local part of a prefixed (``a:Patient``) or Clark name.

    A plain name is returned unchanged, so two spellings match when
    their local parts agree.
    """
    if "}" in name:
        return name.rsplit("}", 1)[-1]
    if ":" in name:
        return name.rsplit(":", 1)[-1]
    return name


class Extensions:
    """Build an ordered selection of mixins.

    Each registration method may be used as a decorator
    (``@ext.for_type(...)``), which registers the decorated class and
    returns it, or called directly (``ext.for_type(name, mixin=Cls)``).
    A binding takes a :meth:`snapshot` before resolving any selectors.
    Later matching registrations have higher precedence. Selectors are
    optional by default; pass ``required=True`` to require a match at
    declaration or occurrence resolution. Legacy XSD ``for_path`` always
    requires a resolvable declaration.
    """

    def __init__(
        self,
        *,
        collection: str = "python",
        revision: str = "unversioned",
        extension_policy: ExtensionPolicy | None = None,
    ) -> None:
        """Start a registry with stable provenance and an optional resolved policy.

        A supplied policy applies when binding omits an override. An override
        can narrow its permissions but cannot weaken required validation or
        enable a capability the policy prohibits.
        """
        _id_component(collection)
        _id_component(revision)
        if extension_policy is not None and not isinstance(extension_policy, ExtensionPolicy):
            raise TypeError("registry extension_policy must be an ExtensionPolicy or None")
        self._extension_policy = extension_policy
        self._origin = (collection, revision)
        self._entries: list[ExtensionRegistration] = []
        self._origins: list[tuple[str, str]] = []
        self._document_rules: list[_Rule] = []
        self._replacements: dict[str, Callable[..., object]] = {}
        # This cache preserves legacy path lookup by declaration tree.
        # Neither the keys nor the predicates keep a compiled schema alive.
        self._resolved_paths: _PathCache = WeakKeyDictionary()

    @property
    def extension_policy(self) -> ExtensionPolicy | None:
        """The resolved policy carried into binding, if one was supplied."""
        return self._extension_policy

    def _check_operation_includes(self, policy: ExtensionPolicy) -> None:
        declared: dict[str, set[str]] = {}
        for entry, (collection, revision) in zip(self._entries, self._origins, strict=True):
            key = f"{collection}@{revision}"
            for owner in _mro(entry.mixin)[:-1]:
                for name, member in _class_dict(owner).items():
                    if not name.startswith("_") and _is_operation(member):
                        declared.setdefault(name, set()).add(key)
        for requested in policy.operation_ids:
            collection, delimiter, local = requested.rpartition("#")
            candidates = declared.get(local, set())
            matches = candidates & {collection} if delimiter else candidates
            if not matches:
                raise ValueError(f"unknown published operation {requested!r}")
            if len(matches) != 1:
                raise ValueError(
                    f"ambiguous published operation {requested!r}; use its collection ID"
                )
            if not policy.allows_operation(local, collection=next(iter(matches)), default=False):
                raise ValueError(f"included operation {requested!r} cannot be excluded")

    def include(
        self,
        other: "Extensions",
        *,
        only: Iterable[type] | None = None,
        exclude: Iterable[type] = (),
    ) -> None:
        """Append a copy of *other*'s current registrations in their order.

        Filters select classes by identity. Every class listed in ``only``
        or ``exclude`` must be registered in *other*; no class can appear
        in both filters. Invalid filters raise :exc:`ValueError` without
        changing this builder. Filters affect mixin registrations, so
        document-level rules are included regardless of the filters.
        A replacement is copied only when its winning definition is included.
        Conflicting document rules raise :exc:`ValueError` before any copy.
        """
        entries = tuple(other._entries)
        available = {id(entry.mixin) for entry in entries}
        included = available if only is None else {id(mixin) for mixin in only}
        excluded = {id(mixin) for mixin in exclude}
        if included - available:
            raise ValueError("unknown mixin in only filter")
        if excluded - available:
            raise ValueError("unknown mixin in exclude filter")
        if only is not None and included & excluded:
            raise ValueError("a mixin cannot appear in both only and exclude filters")
        selected = included - excluded
        copied = [
            (entry, origin)
            for entry, origin in zip(entries, other._origins, strict=True)
            if id(entry.mixin) in selected
        ]
        document_rules = self._document_rules.copy()
        for rule in other._document_rules:
            self._insert_document_rule(document_rules, rule)

        replacements = other._replacements
        if replacements:
            surviving = [*other._document_rules]
            for index, (entry, origin) in enumerate(copied):
                surviving.extend(_mixin_rules(entry.mixin, origin, entry.selector, index))
            self._replacements.update(
                (rule.spec.qualified_id, rule.function)
                for rule in surviving
                if replacements.get(rule.spec.qualified_id) is rule.function
            )
        self._entries.extend(entry for entry, _ in copied)
        self._origins.extend(origin for _, origin in copied)
        self._document_rules = document_rules

    def snapshot(self, binding: str) -> ExtensionSnapshot:
        """Freeze these registrations for ``xsd``, ``rng``, ``xml``, ``json``,
        ``toml`` or ``yaml``.

        Both RELAX NG syntaxes use ``rng``. An unknown binding raises
        :exc:`ValueError`; a selector unsupported by that binding raises
        :class:`~pyxsd.PyXSDError`. Select a target-specific group before
        snapshotting a library with variants for multiple bindings.
        """
        return ExtensionSnapshot(
            binding, tuple(self._entries), _rules=self._rules(), _origins=tuple(self._origins)
        )

    def describe(self) -> ExtensionInventory:
        """Describe this builder's public members and published operations.

        Inspection does not resolve predicates, bind a document, invoke
        descriptors or call operations. Identical selectors use normal
        mixin precedence; different selectors may still overlap on a
        concrete binding. An unsupported annotation, signature or default
        on a winning operation raises :exc:`TypeError`.
        """
        inventory = _inventory(tuple(self._entries))
        rules = tuple(
            _replace(rule.spec, selector=inventory.selectors[rule.registration])
            if rule.registration is not None
            else rule.spec
            for rule in self._rules()
        )
        return _replace(
            inventory,
            rules=rules,
            prerequisites=tuple(dict.fromkeys(rule.requires for rule in rules)),
        )

    def for_document(
        self, function: Callable[..., object], *, replace: bool = False
    ) -> Callable[..., object]:
        """Register a decorated rule receiving the whole document.

        Registering the same function again is harmless. Use ``replace=True``
        to replace an existing definition with the same qualified ID.
        """
        rule = _make_rule(function, self._origin, None, None)
        self._insert_document_rule(self._document_rules, rule, replace=replace)
        return function

    @staticmethod
    def _insert_document_rule(entries: list[_Rule], rule: _Rule, *, replace: bool = False) -> None:
        for index, prior in enumerate(entries):
            if rule.spec.qualified_id == prior.spec.qualified_id:
                if rule.function is not prior.function and not replace:
                    raise ValueError(f"duplicate validation rule {rule.spec.qualified_id}")
                entries[index] = rule
                return
        entries.append(rule)

    def replace_rule(self, function: Callable[..., object]) -> None:
        """Prefer a registered definition for its qualified ID.

        Other definitions for that ID become inactive, including where the
        replacement's selector does not match. The replacement must be
        registered in this collection before the next snapshot.
        """
        rule = _make_rule(function, self._origin, None, None)
        self._replacements[rule.spec.qualified_id] = function

    def _rules(self) -> tuple[_Rule, ...]:
        by_id: dict[str, Callable[..., object]] = {}
        rules = [
            rule
            for index, (entry, origin) in enumerate(zip(self._entries, self._origins, strict=True))
            for rule in _mixin_rules(entry.mixin, origin, entry.selector, index)
        ]
        rules.extend(self._document_rules)
        selected = []
        for rule in rules:
            key = rule.spec.qualified_id
            if self._replacements.get(key, rule.function) is not rule.function:
                continue
            if by_id.setdefault(key, rule.function) is not rule.function:
                raise ValueError(f"duplicate validation rule {key}")
            selected.append(rule)
        if missing := self._replacements.keys() - by_id.keys():
            raise ValueError(f"unregistered replacement rule {min(missing)}")
        return tuple(selected)

    def register_operation(
        self, selector: ExtensionSelector, function: Callable[..., object]
    ) -> None:
        """Register a decorated free function for an existing selector shape.

        Pass an :class:`~pyxsd.ExtensionSelector` as exposed by :meth:`snapshot`.
        The function's first argument receives the selected binding object.
        The function keeps its local name and follows normal registration
        precedence. Its contract is checked when published by :meth:`describe`.

        :raises TypeError: If the selector arguments are invalid or the function
            lacks :func:`~pyxsd.operation`.
        :raises ValueError: If the selector kind or receiver is unknown or
            incompatible, or the function name is private.
        """
        if not _is_operation(function):
            raise TypeError("register_operation requires an @operation-decorated function")
        name = function.__name__
        if not name.isidentifier() or name.startswith("_"):
            raise ValueError("register_operation requires a public function name")
        if not isinstance(selector, ExtensionSelector):
            raise TypeError("register_operation selector must be an ExtensionSelector")
        try:
            _ = selector.bindings
        except KeyError as exc:
            raise ValueError(f"unknown operation selector {selector.kind!r}") from exc
        receiver = "view" if selector.kind in _VIEW_SELECTORS else "direct"
        if selector.receiver != receiver:
            raise ValueError(f"invalid receiver for operation selector {selector.kind!r}")

        # Register the original function as a normal layout-neutral mixin
        # method. This keeps snapshots, matching and later overrides on the
        # original binding path, with no competing method registry.
        mixin = type(f"_{name}_operation", (), {"__slots__": (), name: function})
        arguments = selector.arguments
        keywords = _KEYWORD_SELECTOR_ARGS.get(selector.kind, ())
        start = len(arguments) - len(keywords)
        kwargs = dict(zip(keywords, arguments[start:], strict=True))
        register = getattr(Extensions, selector.kind)
        register(self, *arguments[:start], **kwargs, mixin=mixin, required=selector.required)

    # -- registration -------------------------------------------------

    def for_type(self, name: str, mixin: type | None = None, *, required: bool = False) -> Any:
        """Registers *mixin* for a type by name.

        *name* is a plain local name (``"Code"``) or a Clark name
        (``"{uri}Code"``). Without ``mixin``, returns a decorator that
        registers the decorated class.
        """

        def matches(er: Any) -> bool:
            return er.name == name or getattr(er, "expandedName", None) == name

        return self._register("for_type", (name,), mixin, required, matcher=matches)

    def for_namespace(
        self, uri: str | None, mixin: type | None = None, *, required: bool = False
    ) -> Any:
        """Registers *mixin* for every type declared in namespace *uri*.

        An empty or ``None`` *uri* selects declarations that have no
        namespace.
        """

        def matches(er: Any) -> bool:
            name = getattr(er, "name", None)
            expanded = getattr(er, "expandedName", None)
            # ``expandedName`` is ``clark(namespace, name)``; matching it
            # against the same spelling built from *uri* compares the
            # namespace exactly (a URI containing ``}`` cannot alias a
            # prefix of another).
            return name is not None and expanded == clark(uri, name)

        return self._register("for_namespace", (uri,), mixin, required, matcher=matches)

    def for_kind(
        self,
        kind: str,
        *,
        derived_from: str | None = None,
        mixin: type | None = None,
        required: bool = False,
    ) -> Any:
        """Registers *mixin* for types of *kind* (``simpleType`` or
        ``complexType``).

        With *derived_from*, only types whose ``superClassNames`` list
        the given base (matched by local or expanded spelling) qualify.
        """

        def matches(er: Any) -> bool:
            if type(er).__name__.lower() != kind.lower():
                return False
            if derived_from is None:
                return True
            supers = getattr(er, "superClassNames", None) or ()
            wanted = _local_spelling(derived_from)
            return any(_local_spelling(str(super)) == wanted for super in supers)

        return self._register("for_kind", (kind, derived_from), mixin, required, matcher=matches)

    def for_path(self, path: str, mixin: type | None = None, *, required: bool = False) -> Any:
        """Registers *mixin* for the type of the element at an instance *path*.

        *path* names element declarations from the document root down
        (``"/ClinicalDocument/recordTarget/patient"``); every segment is
        a local element name. The final segment's declaration
        contributes the selected type — its inline anonymous type when
        one is declared, else the referenced global type — matched
        later by ER identity, never by the anonymous type's synthesized
        (and collidable) name. Resolution happens at class-building
        time against the composed declaration tree; a segment matching
        no declaration fails the compile loudly. Traversal stays within
        each element's own content model — the base chain of an
        extension-typed element is not followed, so a segment naming a
        base-declared child dangles loudly too.
        """
        return self._register("for_path", (path,), mixin, required, matcher=path)

    def where(
        self, predicate: Callable[[Any], bool], mixin: type | None = None, *, required: bool = False
    ) -> Any:
        """Registers *mixin* for every type ER satisfying *predicate*."""
        if not callable(predicate):
            raise TypeError("xsd register extension where: predicate must be callable")
        return self._register("where", (predicate,), mixin, required, matcher=predicate)

    def for_element(
        self,
        name: str,
        *,
        fallback: str | None = None,
        mixin: type | None = None,
        required: bool = False,
    ) -> Any:
        """Register for an exact expanded element name in RELAX NG or lexical XML.

        Use a Clark name for a namespaced element, or a local name for
        an element without a namespace. With ``fallback="view"``, RELAX NG
        may use an occurrence view for matches without a unique route.
        """
        _element_name(name)
        if fallback not in (None, "view"):
            raise ValueError(
                "rng/xml register extension for_element: fallback must be 'view' or None"
            )
        return self._register("for_element", (name, fallback), mixin, required)

    def for_route(self, route_id: str, *, mixin: type | None = None, required: bool = False) -> Any:
        """Register for one stable RELAX NG projection route.

        The route ID is an opaque nonempty string without whitespace,
        resolved by the owning projection.
        """
        if not isinstance(route_id, str) or not route_id or any(c.isspace() for c in route_id):
            raise ValueError("rng register extension for_route: expected a nonempty route ID token")
        return self._register("for_route", (route_id,), mixin, required)

    def for_node(
        self,
        *,
        path: str | None = None,
        predicate: Callable[[Any], bool] | None = None,
        mixin: type | None = None,
        required: bool = False,
    ) -> Any:
        """Register for lexical XML nodes by *path* or *predicate*.

        Supply exactly one selector. A predicate receives the unmodified
        lexical node. A path is absolute, uses Clark names, and accepts
        one-based indices among siblings of the same name.
        """
        if path is not None and predicate is None:
            _element_path(path, "xml", "for_node")
        elif path is not None or not callable(predicate):
            raise TypeError(
                "xml register extension for_node: supply a path or a callable predicate"
            )
        return self._register("for_node", (path, predicate), mixin, required)

    def for_occurrence(
        self, path: str, *, mixin: type | None = None, required: bool = False
    ) -> Any:
        """Register for XML occurrence views at an absolute element *path*.

        Paths use Clark names and optional one-based same-name indices.
        The selector applies to elements in the document, not declarations
        or their generated type classes.
        """
        _element_path(path, "xsd/rng/xml", "for_occurrence")
        return self._register("for_occurrence", (path,), mixin, required, receiver="view")

    def for_pointer(
        self, pointer: str, *, mixin: type | None = None, required: bool = False
    ) -> Any:
        """Register for JSON, TOML or YAML views at an exact RFC 6901 pointer.

        The empty pointer selects the document root.
        """
        _pointer(pointer, "json/toml/yaml", "for_pointer")
        return self._register("for_pointer", (pointer,), mixin, required, receiver="view")

    def for_schema(
        self,
        resource: str | None,
        schema_pointer: str,
        *,
        mixin: type | None = None,
        required: bool = False,
    ) -> Any:
        """Register for JSON views with a proven application of a schema.

        Use the fragment-free resource identifier (``None`` for the anonymous
        root) and an RFC 6901 pointer relative to that resource's root.
        """
        if resource is not None and (
            not isinstance(resource, str)
            or not resource
            or "#" in resource
            or any(c.isspace() for c in resource)
        ):
            raise ValueError(
                "json register extension for_schema: invalid schema resource identifier"
            )
        _pointer(schema_pointer, "json", "for_schema")
        return self._register(
            "for_schema", (resource, schema_pointer), mixin, required, receiver="view"
        )

    # -- XSD lookup -----------------------------------------------------

    def mixins_for(self, er: Any, schema: Any = None) -> tuple[type, ...]:
        """Return the XSD mixins matching type ER *er* in precedence order.

        A mixin appears only once, at its highest matching priority. The
        optional owning schema ER resolves declaration paths; without it,
        paths are skipped. Required-match checks are the compiler's job.
        """
        return self._for_xsd().mixins_for(er, schema)

    def _for_xsd(self) -> "_XsdSelection":
        return _XsdSelection(self.snapshot("xsd"), self._resolved_paths)

    @staticmethod
    def _declaration_type_er(element: Any) -> Any:
        """The type ER *element* declares, or ``None`` for a built-in.

        An inline type child wins: the anonymous ER itself, whose
        synthesized name is bookkeeping and can collide. Otherwise the
        ``type`` attribute names a global declaration, looked up in the
        composed component table by ER (full spelling first, then local
        part, as ``typeFromName`` looks classes up). Element reference
        sites contribute the referred declaration.
        """
        if getattr(element, "isElementRef", False):
            return Extensions._declaration_type_er(element.referredElement)
        for child in getattr(element, "processedChildren", None) or ():
            if child is not None and type(child).__name__ in _TYPE_NAMES:
                return child
        reference = element.resolvedTypeName()
        if reference is None:
            return None
        table = getattr(element.getSchema(), "components", None)
        if table is None:
            return None
        if reference.startswith("{"):
            return table.getFromName(
                local_name(reference), kind="type", namespace=namespace_of(reference), warn=False
            )
        found = table.getFromName(reference, kind="type", warn=False)
        if found is None and local_part(reference) != reference:
            found = table.getFromName(local_part(reference), kind="type", warn=False)
        return found

    def _register(
        self,
        kind: str,
        arguments: tuple[object, ...],
        mixin: type | None,
        required: bool,
        *,
        matcher: Callable[[Any], bool] | str | None = None,
        receiver: str = "direct",
    ) -> Any:
        selector = ExtensionSelector(kind, arguments, required, receiver)
        if not isinstance(required, bool):
            raise TypeError(
                _diagnostic(
                    "/".join(selector.bindings), "register", kind, "required must be a boolean"
                )
            )

        def register(cls: type) -> type:
            if not isinstance(cls, type):
                raise TypeError(
                    _diagnostic(
                        "/".join(selector.bindings), "register", kind, "mixin must be a class"
                    )
                )
            if kind == "for_occurrence":
                from pyxsd.extension_views import _check_xml_view_mixin

                _check_xml_view_mixin(cls, "/".join(selector.bindings), selector._label())
            self._entries.append(ExtensionRegistration(matcher, cls, selector))
            self._origins.append(self._origin)
            return cls

        if mixin is None:
            return register
        register(mixin)
        return None


class _XsdSelection:
    """Resolve one frozen selection against an owning XSD declaration tree."""

    def __init__(self, snapshot: ExtensionSnapshot, path_cache: _PathCache) -> None:
        from pyxsd.extension_views import _XmlViewSelection

        self.snapshot = snapshot
        self._declaration_indices = tuple(
            index
            for index, entry in enumerate(snapshot.registrations)
            if entry.selector.receiver == "direct"
        )
        self._declarations = tuple(
            snapshot.registrations[index] for index in self._declaration_indices
        )
        self._building_matches: dict[int, tuple[int, ...]] = {}
        self._class_matches: dict[int, tuple[int, ...]] = {}
        self.xml_views = _XmlViewSelection(snapshot, self._direct_matches)
        self._path_entries = tuple(
            (path, entry.selector)
            for entry in self._declarations
            if isinstance(path := entry.matcher, str)
        )
        self._path_cache = path_cache
        self._schema: Any = None

    def _resolve_paths(self, schema: Any) -> dict[str, Callable[[Any], bool]]:
        if schema is None or not self._path_entries:
            return {}
        resolved = self._path_cache.setdefault(schema, {})
        for path, selector in self._path_entries:
            if path not in resolved:
                try:
                    resolved[path] = self._compile_path(path, schema)
                except PyXSDError as exc:
                    raise PyXSDError(
                        _diagnostic("xsd", "compile", selector._label(), str(exc))
                    ) from exc
        return resolved

    @staticmethod
    def _matches(
        entry: ExtensionRegistration, er: Any, paths: dict[str, Callable[[Any], bool]]
    ) -> bool:
        matcher = entry.matcher
        if isinstance(matcher, str):
            matcher = paths.get(matcher)
        return matcher is not None and matcher(er)

    def mixins_for(self, er: Any, schema: Any) -> tuple[type, ...]:
        paths = self._resolve_paths(schema)
        # Evaluate legacy predicates in registration order, then apply precedence.
        matches = tuple(
            index
            for index, entry in zip(self._declaration_indices, self._declarations, strict=True)
            if self._matches(entry, er, paths)
        )
        self._building_matches.setdefault(id(er), matches)
        entries = self.snapshot.registrations
        return _winning_mixins(entries[index] for index in reversed(matches))

    def class_created(self, er: Any, cls: type) -> None:
        # Keep the selection made during construction. Inspection must not
        # re-run a declaration predicate or infer a match from a shared mixin.
        self._class_matches[id(cls)] = self._building_matches.pop(id(er))

    def _direct_matches(self, cls: type) -> tuple[int, ...]:
        return tuple(
            sorted(
                {index for owner in _mro(cls) for index in self._class_matches.get(id(owner), ())}
            )
        )

    def prepare(self, schema: Any) -> None:
        self._schema = schema
        required = tuple(entry for entry in self._declarations if entry.selector.required)
        for entry in self._unmatched(required):
            raise PyXSDError(
                _diagnostic(
                    "xsd", "compile", entry.selector._label(), "no required declaration matched"
                )
            )

    def unmatched(self) -> tuple[ExtensionRegistration, ...]:
        optional = tuple(entry for entry in self._declarations if not entry.selector.required)
        return self._unmatched(optional)

    def _unmatched(
        self, entries: tuple[ExtensionRegistration, ...]
    ) -> tuple[ExtensionRegistration, ...]:
        if not entries:
            return ()
        schema = self._schema
        # Include lazy alternative declarations without requesting their classes.
        types = [schema]
        types.extend(
            er
            for declarations in schema.components.values()
            for er in declarations
            if type(er).__name__ in _TYPE_NAMES
        )
        paths = self._resolve_paths(schema)
        return tuple(
            entry for entry in entries if not any(self._matches(entry, er, paths) for er in types)
        )

    def class_error(self, er: Any, bases: tuple[type, ...], failure: TypeError) -> str | None:
        direct = {id(base) for base in bases}
        paths = self._resolve_paths(er.getSchema()) if self._path_entries else {}
        selectors = [
            entry.selector._label()
            for entry in self._declarations
            if id(entry.mixin) in direct and self._matches(entry, er, paths)
        ]
        if not selectors:
            return None
        phase = "load" if getattr(er.getSchema(), "compiledSchema", None) is not None else "compile"
        reason = " ".join(str(failure).split())
        return _diagnostic("xsd", phase, ", ".join(selectors), f"type {er.name!r}: {reason}")

    def _compile_path(self, path: str, schema: Any) -> Callable[[Any], bool]:
        """Resolves *path* to a predicate over the final segment's type ER.

        The root segment matches a global element declaration of the
        composed schema; each next segment matches a child element
        declaration inside the current element's type ER. The final
        segment's element contributes the selected type ER. Any
        unresolved segment is a programming error in the registry's
        user: loud, naming the path.
        """
        segments = [segment for segment in path.split("/") if segment]
        if not segments:
            raise PyXSDError(f"extension path {path!r} names no element declarations")
        element = self._match(segments[0], list(getattr(schema, "elements", None) or ()), path)
        for segment in segments[1:]:
            children = self._child_elements(Extensions._declaration_type_er(element))
            element = self._match(segment, children, path)
        type_er = Extensions._declaration_type_er(element)
        if type_er is None:
            raise PyXSDError(
                f"extension path {path!r} reaches a declaration of no schema-declared type "
                "(anyType or anySimpleType); no type ER can carry the mixin"
            )
        selected = ref(type_er)
        return lambda er: er is selected()

    @staticmethod
    def _match(segment: str, candidates: list, path: str) -> Any:
        """The one element declaration named *segment*, or a loud failure."""
        matches = [er for er in candidates if er is not None and er.name == segment]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise PyXSDError(
                f"extension path {path!r} has no element declaration named '{segment}'"
            )
        raise PyXSDError(
            f"extension path {path!r} is ambiguous: '{segment}' matches several "
            "element declarations in the same content model"
        )

    @staticmethod
    def _child_elements(type_er: Any) -> list:
        """The element declarations inside *type_er*'s content model."""
        getter = getattr(type_er, "getElements", None)
        if not callable(getter):
            return []
        return list(getter() or ())


#: The convention method a mixin may define: ``__pyxsd_validate__(self)``
#: returning an iterable of :class:`~pyxsd.validation.ValidationIssue`
#: findings or plain message strings.
_HOOK_NAME = "__pyxsd_validate__"


def run_validation_hooks(instance: Any, *, element: str | None = None) -> None:
    """Runs the mixin validation hook of *instance*, if its type has one.

    The binding machinery calls this after base XSD validation has
    accepted a successfully constructed value — element instances at the
    end of ``SchemaBase.makeInstanceFromTag``, and attribute values in
    ``Attribute.__set__`` after their conversion succeeded — so a hook
    adds findings on top of base validation instead of replacing it. An
    instance whose type defines no ``__pyxsd_validate__`` costs one
    ``getattr`` and nothing else.

    Each finding is normalized and appended to the active instance
    report (the one the running parse installed, via
    :func:`pyxsd.schema_context.active_report`; outside any parse the
    finding is logged, like every other assignment-time diagnostic):

    - a plain ``str`` becomes an error with code ``"extension-validation"``;

    - a :class:`~pyxsd.validation.ValidationIssue` keeps its own
      severity, code and message, with ``phase`` forced to
      ``"instance"`` and ``element`` filled from the declaring name when
      the issue carries none;

    - any other finding is recorded as one error with code
      ``"extension-error"`` naming the unsupported type, and the rest of
      the findings are still processed.

    A hook returning ``None`` or an empty iterable adds no finding; any
    other non-iterable return — ``0`` and ``False`` included — is one
    unsupported finding, not a silently empty result.

    An exception from the hook — raised or raised while its findings are
    consumed — is caught and recorded as one ``extension-error`` issue;
    binding continues.

    - ``instance`` - the successfully constructed value (the element
      instance, or the converted attribute value).

    - ``element`` - the declaring name to fill a finding's ``element``
      with when the finding carries none: the attribute name at the
      attribute call site; ``None`` at the element call site, where the
      instance's bound ``_name_`` (or the class name) is used.
    """
    hook = getattr(type(instance), _HOOK_NAME, None)
    if hook is None:
        return
    report = active_report()
    fallback = element or getattr(instance, "_name_", None) or type(instance).__name__
    try:
        findings = hook(instance)
        # Normalize the return shape before iterating. ``None`` is no
        # findings, a bare finding is that one finding (a plain ``str``
        # would otherwise come out one error per character), and any
        # other non-iterable — ``0`` and ``False`` included — is one
        # unsupported finding rather than a falsy result with nothing to
        # iterate.
        if findings is None:
            findings = ()
        elif isinstance(findings, (str, ValidationIssue)):
            findings = (findings,)
        else:
            try:
                findings = iter(findings)
            except TypeError:
                findings = (findings,)
        for finding in findings:
            if isinstance(finding, str):
                _record(report, IssueSeverity.ERROR, "extension-validation", finding, fallback)
            elif isinstance(finding, ValidationIssue):
                _record(
                    report,
                    finding.severity,
                    finding.code,
                    finding.message,
                    finding.element if finding.element is not None else fallback,
                )
            else:
                _record(
                    report,
                    IssueSeverity.ERROR,
                    "extension-error",
                    f"the {_HOOK_NAME} hook returned an unsupported finding "
                    f"of type {type(finding).__name__}",
                    fallback,
                )
    except Exception as exc:
        _record(
            report,
            IssueSeverity.ERROR,
            "extension-error",
            f"the {_HOOK_NAME} hook raised {type(exc).__name__}: {exc}",
            fallback,
        )


def _record(
    report: Any,
    severity: IssueSeverity,
    code: str,
    message: str,
    element: str | None,
) -> None:
    """Appends one normalized hook finding, forcing the instance phase.

    ``phase="instance"`` is passed explicitly so a finding is never
    attributed to the schema phase, whatever report it lands on.
    """
    report_or_log(report, severity, code=code, message=message, element=element, phase="instance")
