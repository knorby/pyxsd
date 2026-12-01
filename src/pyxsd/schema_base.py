import logging
import xml.etree.ElementTree as ElementTree
from typing import Any, ClassVar
from weakref import WeakKeyDictionary

from pyxsd import xsi
from pyxsd.binding import BindingPolicy, ParseModes
from pyxsd.content_model import (
    first_required_name,
    locally_declared_element,
    match_content_with_open_content,
    particle_names,
)
from pyxsd.derivation import (
    combinedBlock,
    derivationMessage,
    derived_from_union_member,
    is_valid_xsi_type,
    is_validly_derived,
)
from pyxsd.extensions import run_validation_hooks
from pyxsd.namespaces import XML_NS, NamespaceError, local_name, namespace_of
from pyxsd.schema_context import (
    current_context,
    overridden_parser_host,
    source_location,
    source_scoped,
)
from pyxsd.validation import IssueSeverity, report_or_log
from pyxsd.wildcards import NAMESPACE_ANY, WildcardSpec
from pyxsd.xdm.annotations import (
    capture_attribute_occurrence,
    capture_element_occurrence,
    capture_remaining_attributes,
    occurrence_capture_active,
)
from pyxsd.xsd_data_types import (
    AnySimpleType,
    AnyType,
    XsdDataType,
    qname_context,
    xsd_value_key,
)

logger = logging.getLogger(__name__)


def _requires_unsatisfiable_content(model: Any) -> bool:
    """Whether *model* demands content no instance can supply.

    An empty ``choice`` with ``minOccurs`` at least one has no branch to
    satisfy, so the element can never be valid, not even when empty
    (Saxon complex022.n1). An empty ``sequence``/``all`` matches zero
    children and is satisfiable.
    """
    if model is None:
        return False
    if getattr(model, "kind", None) == "choice" and model.min_occurs > 0 and not model.children:
        return True
    return any(_requires_unsatisfiable_content(child) for child in getattr(model, "children", ()))


def _source_location(node, *, attribute=None):
    from dataclasses import replace

    context = current_context()
    if context is not None and context.provenance is not None:
        location = context.provenance.source_location(node)
        if location is not None and attribute is not None:
            return replace(location, attribute=attribute)
        return location
    return None


def _annotation_namespaces(cls, element) -> dict[str, str] | None:
    """In-scope prefix bindings for resolving ``xsi:type`` evidence."""
    parser = cls._parserHost()
    namespace_context = getattr(parser, "namespaceContext", None)
    if namespace_context is None:  # pragma: no cover - generated classes have a host
        return None
    try:
        return namespace_context.bindings_for(element)
    except Exception:  # pragma: no cover - binding context records parsed elements
        return None


def _mode_for(cls) -> BindingPolicy:
    """The binding policy stamped on a generated class (or NAMESPACED)."""
    return getattr(cls, "_parseMode_", ParseModes.NAMESPACED)


def _model_is_empty(model: Any) -> bool:
    """Whether a compiled content model admits no element children.

    The empty model is a childless ``sequence``/``all`` particle, which
    gives the type the ``empty`` content variety: no character content
    is allowed at all (Saxon open012.n3).
    """
    if model is None:
        return False
    return getattr(model, "kind", None) in ("sequence", "all") and not getattr(
        model, "children", ()
    )


def _is_substitution_head(descriptor: Any) -> bool:
    """Whether *descriptor* may head a substitution group.

    Only a *global* element declaration heads a substitution group; a
    particle that references one does so through ``ref`` (which the ER
    run resolves either to the global declaration or to a reference
    site). A local declaration that happens to share the head's name
    does not head anything.
    """
    if descriptor is None:
        return False
    if getattr(descriptor, "isElementRef", False):
        return True
    is_global = getattr(descriptor, "isGlobalDeclaration", None)
    return bool(is_global()) if callable(is_global) else False


def _global_declaration(components, local: str, kind: str, uri: str | None):
    """Returns the *global* declaration named ``local`` in ``uri``.

    Wildcard ``processContents`` checks look up global declarations
    only. A local declaration inside an unrelated type must not satisfy
    a strict wildcard, so candidates are filtered by kind, global
    scope, and expanded name.
    """
    if components is None:
        return None
    entries = components.get(local)
    if not entries:
        return None
    for entry in entries:
        if componentKind(entry) != kind:
            continue
        is_global = getattr(entry, "isGlobalDeclaration", None)
        if is_global is not None and not is_global():
            continue
        namespace = getattr(entry, "getNamespace", None)
        if namespace is not None and namespace() != uri:
            continue
        return entry
    return None


_INHERITABLE_ATTRIBUTE_NAMES_CACHE: "WeakKeyDictionary[Any, frozenset[str]]" = WeakKeyDictionary()
_GET_ELEMENTS_CACHE: "WeakKeyDictionary[Any, tuple[Any, ...]]" = WeakKeyDictionary()


def _inheritable_attribute_names(type_class: Any) -> frozenset[str]:
    """Attribute names a governing type flags ``inheritable``.

    Walks the generated MRO nearest-first so a derived re-declaration
    wins over an inherited one, and reads each attribute descriptor's
    effective ``inheritable`` use (XSD 1.1 §3.4.2.5). Returns the names
    whose use is inheritable.

    The result depends only on the class, so it is cached weakly per
    class: the entry lives as long as the generated class does.
    """
    if type_class is None:
        return frozenset()
    cached = _INHERITABLE_ATTRIBUTE_NAMES_CACHE.get(type_class)
    if cached is not None:
        return cached
    seen: dict[str, bool] = {}
    for klass in getattr(type_class, "__mro__", ()):
        for value in klass.__dict__.values():
            if not isinstance(value, Attribute):
                continue
            name = getattr(value, "name", None)
            if name is None or name in seen:
                continue
            raw = (getattr(value, "tagAttributes", None) or {}).get("inheritable")
            if raw is None:
                xsd_element = getattr(value, "xsdElement", None)
                raw = xsd_element.get("inheritable") if xsd_element is not None else None
            seen[name] = raw is not None and str(raw).strip().lower() in ("true", "1")
    result = frozenset(name for name, inheritable in seen.items() if inheritable)
    _INHERITABLE_ATTRIBUTE_NAMES_CACHE[type_class] = result
    return result


def _defined_declaration_names(parser: Any, kind: str) -> frozenset[str]:
    """Expanded names of the schema's top-level declarations of ``kind``.

    The ``##defined`` wildcard keyword disallows names that resolve to
    an element (or attribute) declaration (XSD 1.1 §3.10.4.1 clauses
    2.1/2.2), so only global declarations count: a local declaration
    sharing the name does not exclude it (the corpus pins wild052.v2).
    The set is computed once per parser — schemas can hold thousands of
    declarations — and holds instance names in the same Clark/bare form
    the matcher compares. The implicit ``xml:*`` attribute declarations
    are not user schema declarations, so they never make a name defined
    (wild054.v1 pins ``xml:lang`` admitted).
    """
    if parser is None:
        return frozenset()
    cache = getattr(parser, "_definedWildcardNames_", None)
    if cache is None:
        collected: dict[str, set[str]] = {"element": set(), "attribute": set()}
        components = getattr(parser, "components", None) or {}
        for entries in components.values():
            for entry in entries:
                entry_kind = componentKind(entry)
                if entry_kind not in collected:
                    continue
                is_global = getattr(entry, "isGlobalDeclaration", None)
                if is_global is None or not is_global():
                    continue
                namespace = getattr(entry, "getNamespace", None)
                try:
                    if namespace is None or namespace() == XML_NS:
                        continue
                    name = entry.instanceName(is_attribute=entry_kind == "attribute", parser=parser)
                except Exception:
                    continue
                if name:
                    collected[entry_kind].add(name)
        cache = {key: frozenset(value) for key, value in collected.items()}
        parser._definedWildcardNames_ = cache
    return cache.get(kind, frozenset())


def nil_content_kind(element: Any) -> str | None:
    """The kind of content a nilled element must not have.

    Returns ``"elements"`` when the element has child elements,
    ``"characters"`` when it has any character content (whitespace
    included: ``xsi:nil`` requires the element to be empty), and
    ``None`` when the element is truly empty. One helper keeps the
    emptiness rule identical for roots and children.
    """
    if list(element):
        return "elements"
    if element.text is not None and element.text != "":
        return "characters"
    return None


class SchemaBase:
    """Serves as the base class for all schema type classes created.

    The pythonic instance tree is built from this class.  This class
    also contains the means to do non-fatal parser error checking.  A
    little bit of the work this class does is also done in the schema
    parser. The schema and xml file do not line up perfectly.  The top
    level element in the schema and the schema tag both contain
    information relevant to the top-level tag in the XML. For this
    reason, the tree building/checking must be started in the same
    location the method ``makeInstanceFromTag`` is called in this
    class.

    Class creation is wired through ``__init_subclass__``: when a class
    is generated from the schema (see
    :meth:`pyxsd.element_representatives.xsd_type.XsdType.clsFor`),
    every :class:`~pyxsd.element_representatives.element.Element` and
    :class:`~pyxsd.element_representatives.attribute.Attribute`
    descriptor placed in the class body is registered under its element
    name in the class's ``_elementNames_``/``_attributeNames_`` lists.
    The descriptors themselves learn their owning class through the
    standard ``__set_name__`` protocol.

    Recoverable validation problems are recorded on the
    :class:`~pyxsd.validation.ValidationReport` resolved through the
    active binding context (which every generated class reaches via
    its ``schema`` stamp) instead of
    being printed. When nothing is attached, issues fall back to the
    ``pyxsd`` logging hierarchy.
    """

    #: Default element bookkeeping for subclasses that declare no
    #: element descriptors of their own (overridden per subclass by
    #: ``__init_subclass__``).
    _elementNames_: ClassVar[list[str]] = []

    #: Default attribute bookkeeping, like ``_elementNames_``.
    _attributeNames_: ClassVar[list[str]] = []

    # Per-instance bookkeeping consumed by the writers, the transform
    # framework, and identity checking. Assigned by the parser and
    # ``makeInstanceFromTag``; annotations only.
    _name_: str
    _attribs_: dict[str, str]
    _value_: list[str] | None
    #: True on a subtree bound by a ``processContents="skip"`` wildcard
    #: (skipped content; identity constraints ignore it). Only skipped
    #: instances carry the assignment; readers use ``getattr(..., False)``.
    _skipped_: bool
    #: False when the governing content admits character data (mixed
    #: content, the ur-type, generic wildcard pass-through), whose text
    #: ``addValueTo`` keeps verbatim. Generated classes are stamped at
    #: class build time; generic instances set it themselves.
    _elementOnly_: bool
    #: Character data that followed the child in the source, recorded
    #: verbatim (significant inside mixed content). Only parse-produced
    #: children carry the assignment; readers use ``getattr(..., None)``.
    _tail_: str

    def __init_subclass__(cls, **kwargs):
        """Collects the descriptor bookkeeping for a new subclass.

        Every ``Element``/``Attribute`` descriptor in the new class
        body is recorded, in declaration order, so the instance-tree
        machinery can find them without per-class closures. Rebinding
        a descriptor inherited from a base class has no effect on the
        base's own bookkeeping.
        """
        super().__init_subclass__(**kwargs)
        elementNames = []
        attributeNames = []
        for attrName, value in cls.__dict__.items():
            if isinstance(value, Element):
                elementNames.append(attrName)
            elif isinstance(value, Attribute):
                attributeNames.append(attrName)
        cls._elementNames_ = elementNames
        cls._attributeNames_ = attributeNames

    def __init__(self, *args):
        """Creates the instances that are in the tree.

        These objects are initialized from within SchemaBase.

        The signature accepts (and ignores) a positional value so the
        generated classes for schema-defined simple types - which
        carry SchemaBase in their method resolution order for the
        ``__init_subclass__`` bookkeeping - can be instantiated with
        the value being validated. Lexical validation happens in the
        data-type ``__new__`` before ``__init__`` is reached.
        """
        self._children_ = []
        self._value_ = None

    def __getattr__(self, name):
        """Provides a helpful error for attributes normal lookup misses.

        ``__getattr__`` is only consulted when regular lookup (the
        class descriptors, the instance dictionary, and the class
        hierarchy) has already failed, so declaring this hook cannot
        change any successful lookup. Internal names keep a plain
        ``AttributeError`` so that copy/pickle/introspection probing
        behaves as usual.
        """
        # Dunder probes from copy, pickle, and introspection: fail plainly.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        try:
            elements = [descriptor.name for descriptor in self._getElements()]
            attributes = list(self.descAttributes())
        except Exception:  # never mask the original lookup failure
            raise AttributeError(name) from None
        raise AttributeError(
            f"{type(self).__name__!r} instance has no attribute {name!r}; "
            f"the schema declares elements {elements} and attributes {attributes}. "
            "Only schema-declared names are available as attributes; use "
            "_children_/_attribs_ for the raw containers."
        )

    # ------------------------------------------------------------------
    # Validation issue plumbing
    # ------------------------------------------------------------------

    @classmethod
    def _report_issue(cls, severity, message, *, code, element=None, **diagnostic):
        """Record a validation issue on the owning parser's report.

        The report is resolved as the active context's binding report
        (set per parse, so a document bound against a shared schema gets
        its own report), then the class's ``schema`` stamp. Falls back
        to logging when neither is attached (for example hand-written
        overlay classes that subclass SchemaBase directly, or writes
        outside any parse).
        """
        report = None
        context = current_context()
        if context is not None:
            report = context.report
        if report is None:
            schema = getattr(cls, "schema", None)
            if schema is not None:
                report = getattr(schema, "report", None)
        if code == "occurrence-min":
            diagnostic.setdefault("location_precision", "container")
        elif diagnostic.get("location") is not None:
            diagnostic.setdefault("location_precision", "exact")
        report_or_log(report, severity, code=code, message=message, element=element, **diagnostic)

    @classmethod
    def _parserHost(cls):
        """The parser-like host of the compile that generated ``cls``.

        Read through the ``schema`` stamp — the only parser seam a
        generated class carries — so per-parse state (the binding
        indexes, namespace context, mode) follows the owning
        :class:`~pyxsd.schema.Schema`. ``None`` for classes with no
        owning schema (hand-written overlay bases, or classes built
        before their compile finished).
        """
        schema = getattr(cls, "schema", None)
        override = overridden_parser_host(schema)
        if override is not None:
            return override
        return getattr(schema, "_host", None)

    @classmethod
    def _report_error(cls, message, *, code, element=None, **diagnostic):
        """Record an error-severity validation issue."""
        cls._report_issue(IssueSeverity.ERROR, message, code=code, element=element, **diagnostic)

    @classmethod
    def _report_warning(cls, message, *, code, element=None, **diagnostic):
        """Record a warning-severity validation issue."""
        cls._report_issue(IssueSeverity.WARNING, message, code=code, element=element, **diagnostic)

    @classmethod
    def _reportStrayCharacters(cls, elementTag, *, empty=False):
        """Reports character data under an element-only content model.

        XSD 1.1 §3.4.3.2 (Element Locally Valid (Complex Type)): an
        element whose governing type's content type is element-only has
        no character content other than whitespace. A content type of
        *empty* admits no character content at all, not even whitespace
        (Saxon open012.n3). Mixed types and simple content are not
        checked here (their text is legal or is the value), and elements
        whose content model could not be compiled keep the legacy
        tolerance. Only direct text of *elementTag* is inspected; deeper
        nodes are checked when the binder recurses into them.
        """
        texts = [elementTag.text]
        texts.extend(child.tail for child in elementTag)
        for text in texts:
            if not text:
                continue
            if empty or text.strip():
                cls._report_error(
                    f"element '{elementTag.tag.split('}')[-1]}' has character "
                    "content but its content model is element-only",
                    code="unexpected-character",
                    element=cls.__name__,
                )
                return

    @classmethod
    def _node_name(cls, node):
        """The name an instance node is matched under.

        Legacy mode keeps the historical local-name comparison; strict
        mode uses ElementTree's Clark tag, which is the expanded name
        for a namespaced node and a plain local name otherwise.
        """
        if getattr(_mode_for(cls), "namespaces", "legacy") == "strict":
            return node.tag
        return node.tag.split("}")[-1]

    @classmethod
    def _instance_name_of(cls, descriptor, *, is_attribute=False):
        """The instance name for a declaration, honoring the active mode."""
        name_fn = getattr(descriptor, "instanceName", None)
        if name_fn is None:
            return getattr(descriptor, "name", None)
        return name_fn(parser=cls._parserHost(), is_attribute=is_attribute)

    @classmethod
    def _qname_bindings(cls, element):
        """The prefix bindings in scope at ``element``, or ``None``.

        Only strict namespace mode resolves ``xs:QName`` values; legacy
        mode keeps lexical comparison (returning ``None`` disables
        resolution for the duration of a binding call).
        """
        if getattr(_mode_for(cls), "namespaces", "legacy") != "strict":
            return None
        parser = cls._parserHost()
        context = getattr(parser, "namespaceContext", None)
        if context is None:
            return None
        return context.bindings_for(element)

    @classmethod
    def _wildcard_element_specs(cls, instance) -> list[WildcardSpec]:
        """Element wildcard constraints visible to ``instance``.

        Specs are gathered along the MRO (least-derived first) so a
        wildcard contributed by an extension base still applies to the
        derived instance.
        """
        specs: list[WildcardSpec] = []
        for klass in reversed(type(instance).__mro__):
            specs.extend(klass.__dict__.get("wildcardElementSpecs_", ()))
        return specs

    @classmethod
    def _wildcard_attribute_specs(cls, instance) -> list[WildcardSpec]:
        """Attribute wildcard constraints visible to ``instance``."""
        specs: list[WildcardSpec] = []
        for klass in reversed(type(instance).__mro__):
            specs.extend(klass.__dict__.get("wildcardAttributeSpecs_", ()))
        return specs

    @classmethod
    def _wildcard_match(
        cls,
        specs: list[WildcardSpec],
        node_name: str,
        target_namespace: str | None,
        defined: frozenset[str] | None = None,
    ) -> WildcardSpec | None:
        """The first wildcard constraint admitting ``node_name``.

        ``node_name`` must be a Clark/expanded name; ``None`` means no
        wildcard admits the node. The XSD 1.1 ``notQName`` exclusions and
        the ``##defined`` keyword are applied when the caller supplies
        the schema's top-level declaration names.
        """
        for spec in specs:
            if spec.allows_name(node_name, target_namespace, defined=defined):
                return spec
        return None

    @classmethod
    def _checkWildcardAttribute(cls, attr, value, spec, parser, *, elementTag=None) -> bool:
        """Checks a wildcard-matched attribute against ``processContents``.

        Returns ``False`` when the attribute should be dropped (an error
        has been reported). ``skip`` accepts unconditionally; ``lax``
        validates when a global declaration exists and otherwise
        accepts; ``strict`` requires a declaration.
        """
        if spec.process_contents == "skip":
            return True
        local = local_name(attr)
        uri = namespace_of(attr)
        components = getattr(parser, "components", None)
        declaration = _global_declaration(components, local, "attribute", uri)
        if declaration is None:
            if spec.process_contents == "strict":
                cls._report_error(
                    f"no declaration found for attribute '{local}' required by a strict wildcard",
                    code="wildcard-no-declaration",
                    element=cls.__name__,
                    location=_source_location(elementTag, attribute=attr),
                )
                if occurrence_capture_active():
                    capture_attribute_occurrence(
                        elementTag,
                        attr,
                        value=value,
                        wildcard=spec,
                        validation_attempted="none",
                    )
                return False
            if occurrence_capture_active():
                capture_attribute_occurrence(
                    elementTag,
                    attr,
                    value=value,
                    wildcard=spec,
                    validation_attempted="partial",
                )
            return True
        actual_type = None
        try:
            declaration.host = parser
            actual_type = declaration.getType()
            actual_type(value)
        except Exception as e:
            cls._report_error(
                f"attribute '{local}' has an invalid value: {e}",
                code=getattr(e, "code", "value"),
                element=cls.__name__,
                location=_source_location(elementTag, attribute=attr),
            )
            if occurrence_capture_active():
                capture_attribute_occurrence(
                    elementTag,
                    attr,
                    governing_declaration=declaration,
                    actual_type=actual_type,
                    value=value,
                    wildcard=spec,
                    validation_attempted="full",
                )
            return False
        if occurrence_capture_active():
            capture_attribute_occurrence(
                elementTag,
                attr,
                governing_declaration=declaration,
                actual_type=actual_type,
                value=value,
                wildcard=spec,
                validation_attempted="full",
            )
        return True

    @classmethod
    def _anyTypeChildInstance(cls, dataTypeClass: Any, elementTag: Any) -> Any:
        """Builds an instance for an ``xs:anyType``-typed child element.

        ``xs:anyType`` is mixed character data plus a lax ``##any``
        wildcard over element children, so an anyType-typed child is not a
        simple type containing child elements: its children bind through
        the wildcard (MS isDefault072, errC007).
        """
        rootName = (
            elementTag.tag
            if _mode_for(cls).namespaces == "strict"
            else elementTag.tag.split("}")[-1]
        )
        instance = dataTypeClass._unvalidated()
        instance._name_ = rootName
        instance._attribs_ = {xsi.xsi_attr_key(key): val for key, val in elementTag.attrib.items()}
        text = elementTag.text
        instance._value_ = [text] if text else None
        instance._children_ = []
        wildcard = WildcardSpec(namespace=NAMESPACE_ANY, process_contents="lax")
        for child in elementTag:
            cls._bindAnyTypeChild(instance, child, wildcard)
        return instance

    @classmethod
    def _bindAnyTypeChild(cls, instance, subElement, spec) -> None:
        """Binds one child of an ``xsd:anyType`` element.

        ``xs:anyType``'s wildcard is lax, so an undeclared child is
        ordinarily not assessed. An explicit ``xsi:type`` names the
        child's type, though, and the normal type-resolution path is
        used for it (a declared child is handled by
        :meth:`_bindWildcardChild` itself). Everything else is bound
        generically.
        """
        parser = cls._parserHost()
        mode = getattr(parser, "mode", None)
        if (
            getattr(mode, "namespaces", "legacy") == "strict"
            and xsi.xsi_type_name(subElement) is not None
        ):
            components = getattr(parser, "components", None)
            declared = _global_declaration(
                components,
                local_name(subElement.tag),
                "element",
                namespace_of(subElement.tag),
            )
            if declared is None:
                subElCls = cls._classForChild(None, subElement)
                if isinstance(subElCls, type) and issubclass(subElCls, SchemaBase):
                    subInstance = subElCls.makeInstanceFromTag(subElement)
                    cls._bindTail(subInstance, subElement)
                    instance._children_.append(subInstance)
                    if occurrence_capture_active():
                        capture_element_occurrence(
                            subElement,
                            xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                            actual_type=subElCls,
                            validation_attempted="full",
                            wildcard=spec,
                            bound=subInstance,
                        )
                    return
        cls._bindWildcardChild(instance, subElement, spec)

    @classmethod
    @source_scoped(2, "subElement")
    def _bindWildcardChild(cls, instance, subElement, spec, memberHeadMap=None) -> None:
        """Binds one child accepted by an element wildcard.

        ``skip`` (and legacy mode) binds generically. ``lax`` validates
        against a matching global declaration when one exists and binds
        generically otherwise. ``strict`` reports
        ``wildcard-no-declaration`` when no declaration matches. A
        strict or lax match is also checked against the XSD 1.1 dynamic
        tighter EDC rule (:meth:`_checkDynamicEDC`).
        """
        parser = cls._parserHost()
        mode = getattr(parser, "mode", None)
        if getattr(mode, "namespaces", "legacy") != "strict":
            subInstance = cls.makeGenericInstance(subElement)
            cls._bindTail(subInstance, subElement)
            instance._children_.append(subInstance)
            if occurrence_capture_active():
                capture_element_occurrence(
                    subElement,
                    xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                    actual_type=None,
                    validation_attempted="none",
                    bound=subInstance,
                )
            return
        if spec.process_contents == "skip":
            # Skipped content has no governing type definition and takes
            # no part in identity-constraint checking ("skipped", XSD 1.1
            # §3.3.4.2; the wild101-104 reading).
            subInstance = cls.makeGenericInstance(subElement, skipped=True)
            cls._bindTail(subInstance, subElement)
            instance._children_.append(subInstance)
            if occurrence_capture_active():
                capture_element_occurrence(
                    subElement,
                    xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                    actual_type=None,
                    validation_attempted="none",
                    wildcard=spec,
                    bound=subInstance,
                )
            return
        local = local_name(subElement.tag)
        uri = namespace_of(subElement.tag)
        components = getattr(parser, "components", None)
        descriptor = _global_declaration(components, local, "element", uri)
        if descriptor is not None:
            if descriptor.isAbstract():
                cls._report_error(
                    f"element '{local}' is declared abstract; "
                    "only its substitution group members may appear in the xml",
                    code="abstract-element",
                    element=cls.__name__,
                )
                if occurrence_capture_active():
                    capture_element_occurrence(
                        subElement,
                        xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                        governing_declaration=descriptor,
                        actual_type=None,
                        validation_attempted="none",
                        wildcard=spec,
                    )
                return
            descriptor.host = parser
            subElCls = cls._classForChild(descriptor, subElement)
            if subElCls is not None:
                cls._checkDynamicEDC(instance, subElement, subElCls, descriptor, memberHeadMap)
                cls._addChildInstance(instance, subElement, subElCls, descriptor, wildcard=spec)
                return
        if spec.process_contents == "lax":
            governing = None
            if xsi.xsi_type_name(subElement) is not None:
                governing = cls._classForChild(None, subElement)
            cls._checkDynamicEDC(instance, subElement, governing, descriptor, memberHeadMap)
            subInstance = cls.makeGenericInstance(subElement)
            cls._bindTail(subInstance, subElement)
            instance._children_.append(subInstance)
            if occurrence_capture_active():
                capture_element_occurrence(
                    subElement,
                    xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                    actual_type=None,
                    validation_attempted="partial",
                    wildcard=spec,
                    bound=subInstance,
                )
            return
        if xsi.xsi_type_name(subElement) is not None:
            # A strict wildcard admits an undeclared child whose
            # ``xsi:type`` supplies the governing type, so no top-level
            # declaration is required (MS addB116).
            governing = cls._classForChild(None, subElement)
            if governing is not None:
                cls._checkDynamicEDC(instance, subElement, governing, None, memberHeadMap)
                if isinstance(governing, type) and issubclass(governing, SchemaBase):
                    subInstance = governing.makeInstanceFromTag(subElement)
                else:
                    subInstance = cls.primitiveValueFor(governing, subElement)
                if subInstance is not None:
                    subInstance._name_ = cls._node_name(subElement)
                    subInstance._descriptor_ = None
                    subInstance._nil_ = False
                    cls._bindTail(subInstance, subElement)
                    instance._children_.append(subInstance)
                    if occurrence_capture_active():
                        capture_element_occurrence(
                            subElement,
                            xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                            actual_type=governing,
                            validation_attempted="full",
                            wildcard=spec,
                            bound=subInstance,
                        )
                # The xsi:type handled the child (an invalid lexical
                # value was already reported); do not also demand a
                # declaration.
                return
        cls._report_error(
            f"no declaration found for element '{local}' required by a strict wildcard",
            code="wildcard-no-declaration",
            element=cls.__name__,
        )
        subInstance = cls.makeGenericInstance(subElement)
        cls._bindTail(subInstance, subElement)
        instance._children_.append(subInstance)
        if occurrence_capture_active():
            capture_element_occurrence(
                subElement,
                xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                actual_type=None,
                validation_attempted="none",
                wildcard=spec,
                bound=subInstance,
            )

    @classmethod
    def _checkDynamicEDC(
        cls,
        instance,
        subElement,
        governing_cls,
        descriptor=None,
        memberHeadMap=None,
    ) -> None:
        """The XSD 1.1 dynamic tighter EDC rule for one wildcard child.

        Element Locally Valid (Complex Type) clause 5: when an element
        is admitted by a wildcard, its governing type definition (the
        ``xsi:type`` class or the wildcard-selected declaration's type)
        must be the same as, or validly substitutable for, the type the
        content model locally declares for the element's expanded name.
        ``processContents="skip"`` never reaches this check (a skipped
        element has no governing type definition). Unresolvable types
        skip rather than reject.
        """
        if governing_cls is None:
            return
        local_cls = cls._locallyDeclaredElementType(instance, subElement, descriptor, memberHeadMap)
        if local_cls is None:
            return
        if is_validly_derived(governing_cls, local_cls) is None:
            return
        if derived_from_union_member(governing_cls, local_cls):
            # A governing type that is (derived from) a member of a
            # locally declared union is compatible (wild066: xs:date is
            # a member of union(xs:date, xs:time); wild067's xs:duration
            # is not).
            return
        elementName = cls._node_name(subElement)
        governingName = getattr(governing_cls, "name", None) or getattr(
            governing_cls, "__name__", governing_cls
        )
        localTypeName = getattr(local_cls, "name", None) or getattr(
            local_cls, "__name__", local_cls
        )
        cls._report_error(
            f"element '{elementName}' is admitted by a wildcard and its governing "
            f"type '{governingName}' is not validly derived from the type "
            f"'{localTypeName}' that the content model locally declares for it",
            code="element-consistent",
            element=cls.__name__,
        )

    @classmethod
    def _locallyDeclaredElementType(
        cls,
        instance,
        subElement,
        descriptor=None,
        memberHeadMap=None,
    ):
        """The type the content model locally declares for a node's name.

        Walks the generated type hierarchy: a restriction replaces the
        base's particle tree, but the locally declared type recurses to
        the base type definition before it is absent (XSD 1.1 §3.8.6.3,
        wild068). A substitution-group member of a declared head is
        *implicitly* contained by the model, and the member's own
        declaration carries the locally declared type.
        """
        nodeName = cls._node_name(subElement)
        head = (memberHeadMap or {}).get(nodeName)
        for klass in type(instance).__mro__:
            model = klass.__dict__.get("_contentModel_")
            if model is None:
                continue
            declaration = locally_declared_element(model, nodeName)
            if declaration is not None:
                return cls._declarationType(declaration)
            if head is not None and locally_declared_element(model, head) is not None:
                return cls._declarationType(descriptor)
        return None

    @staticmethod
    def _declarationType(declaration):
        """The declared type class of a declaration, or ``None``."""
        if declaration is None:
            return None
        getter = getattr(declaration, "getType", None)
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Instance tree construction
    # ------------------------------------------------------------------

    @classmethod
    @source_scoped(1, "elementTag", bind_result=True)
    def makeInstanceFromTag(cls, elementTag, forcedText=None):
        """Takes in a schema type class and its corresponding xml element.

        It then instantiates the class, adds a name from the name in
        the xml element, and then hands the instance and the element to
        other methods to add attributes, elements, and values to this
        instance. It adds these according to the schema classes, and
        not the element. A non-fatal (when possible) error is raised
        when the xml element does not correspond to the schema class.

        Types declared ``abstract`` may not be instantiated directly
        (derived classes may); the violation is recorded on the
        validation report and parsing continues.

        When the class carries simple content (a complex type with
        ``simpleContent``), the element's text is validated and bound
        through the content's simple type instead of the raw
        ``addValueTo`` path.

        - ``elementTag`` - the xml element that corresponds to ``cls``

        - ``forcedText`` - a default or fixed value to use when the
          element has no text of its own
        """
        parser = cls._parserHost()
        element_types = getattr(parser, "_elementTypes", None) if parser is not None else None
        if element_types is not None:
            # Record the governing class of this bound element. A
            # descendant's conditional type assignment may need an
            # ancestor's inheritable attributes (XSD 1.1 §3.4.2.5).
            element_types[id(elementTag)] = cls
        content_cls = getattr(cls, "_simpleContentType_", None)
        if not isinstance(content_cls, type):
            content_cls = None
        if content_cls is None:
            instance = cls()
        else:
            instance = cls._simpleContentInstance(elementTag, content_cls, forcedText)
        instance._name_ = cls._node_name(elementTag)
        if cls.__dict__.get("abstract_"):
            cls._report_error(
                f"type '{cls.__name__}' is declared abstract and may not be instantiated directly",
                code="abstract-type",
                element=instance._name_,
            )
        if not isinstance(instance, SchemaBase):
            # The ``raw`` invalid-value policy bound a failed simple
            # content as a plain datatype value (see
            # ``_rawPrimitiveValue``), which carries no SchemaBase
            # binding methods. It keeps the name and the raw containers
            # it was built with; nothing here can check it further, and
            # no mixin validation hook runs on it — the value never
            # validated.
            return instance
        cls.addAttributesTo(instance, elementTag)
        cls.addElementsTo(instance, elementTag)
        if content_cls is None:
            cls.addValueTo(instance, elementTag)

        if any(klass.__dict__.get("_assertions_") for klass in cls.__mro__):
            from pyxsd.assertions import check_element_assertions

            check_element_assertions(cls, elementTag)

        # Mixin validation hook: after base XSD validation, with the
        # attributes and children bound, so a hook sees the whole bound
        # node. ``makeInstanceFromTag`` builds exactly one element
        # instance, and the simple-content value it constructed through
        # ``_simpleContentInstance`` is hooked here and nowhere else, so
        # one construction is one hook call. A simple-content element
        # whose value failed validation is the unvalidated shell (its
        # ``_value_`` stays ``None``) and is skipped.
        if content_cls is None or getattr(instance, "_value_", None) is not None:
            run_validation_hooks(instance)

        return instance

    @classmethod
    def _simpleContentInstance(cls, elementTag, contentCls, forcedText):
        """Builds a simple-content element through its content type.

        The content class carries the lexical validation and any facet
        constraints; the element instance itself is typed by the same
        base, so the bound ``_value_`` is the validated one.  An invalid
        value is reported with code ``value`` and yields an unvalidated
        instance (or the raw text under the ``raw`` policy). A
        simple-content element admits no child elements (Saxon
        open016.n1).
        """
        if list(elementTag):
            cls._report_error(
                f"the '{elementTag.tag.split('}')[-1]}' element has a simple "
                "type but contains child elements",
                code="unexpected-element",
                element=cls.__name__,
            )
        text = elementTag.text
        if text is None and forcedText is not None:
            text = forcedText
        lexical = text if text is not None else ""
        try:
            with qname_context(cls._qname_bindings(elementTag)):
                typed = contentCls(lexical)
                instance = cls(lexical)
        except (TypeError, ValueError) as e:
            cls._report_error(
                f"the value of the '{elementTag.tag.split('}')[-1]}' element "
                f"is not valid for its type: {e}",
                code=getattr(e, "code", "value"),
                element=cls.__name__,
                constraint=getattr(e, "constraint", None),
            )
            if _mode_for(cls).invalid_value == "raw":
                raw = cls._rawPrimitiveValue(elementTag, elementTag.text)
                if forcedText is not None and elementTag.text is None:
                    raw._value_ = [forcedText]
                return raw
            # A simple-content complex type is ordinarily a datatype
            # subclass, but a restriction of a complex type (for example
            # Saxon CTA cta0001's messageTypeDate) is not; fall back to a
            # bare shell there.
            unvalidated_factory = getattr(cls, "_unvalidated", None)
            unvalidated = unvalidated_factory() if unvalidated_factory is not None else cls()
            unvalidated._attribs_ = dict(elementTag.attrib)
            unvalidated._value_ = None
            unvalidated._children_ = []
            return unvalidated
        instance._attribs_ = dict(elementTag.attrib)
        instance._value_ = [str(typed)]
        instance._children_ = list(elementTag)
        return instance

    @classmethod
    def addAttributesTo(cls, instance, elementTag):
        """Called by ``makeInstanceFromTag()``.

        Adds attributes according to the schema by calling
        ``getAttributesFromTag()``. The attributes are then checked.
        """
        tagsUsed = instance.getAttributesFromTag(elementTag)
        instance.checkAttributes(tagsUsed, elementTag)
        if occurrence_capture_active():
            capture_remaining_attributes(elementTag)

    def getAttributesFromTag(self, elementTag):
        """Adds attributes to the ``_attribs_`` dictionary in the
        instance.

        Only attributes in the type classes are added. All of the
        attribute values are validated against descriptors in the
        Attribute class in element_representatives. The only exception
        to this procedure is for namespace and schemaLocation tags, as
        the program currently does not have any mechanism to actually
        check these.

        - ``elementTag``: the xml element that the instance represents
        """
        self._attribs_ = {}
        usedAttributes = []
        # QName-valued attributes resolve against this element's in-scope
        # prefix bindings (strict mode only).
        with qname_context(self._qname_bindings(elementTag)):
            # Built-in XSI-namespace attributes (xsi:nil, xsi:type,
            # xsi:schemaLocation, xsi:noNamespaceSchemaLocation) are stored
            # under their conventional display spelling so the writers emit
            # valid xml (the document's own xmlns:xsi declaration, a plain
            # attribute here, keeps the output reparseable). Any other
            # attribute in the xsi namespace is not special: it passes
            # through the ordinary declaration/wildcard checks below
            # (attMd001-011).
            for attr in elementTag.attrib:
                if "xmlns" in attr or xsi.is_builtin_xsi_attribute(attr):
                    displayKey = xsi.xsi_attr_key(attr)
                    value = elementTag.attrib[attr]
                    if displayKey == "xsi:nil":
                        # xsi:nil is governed by its built-in xs:boolean
                        # declaration, not by any wildcard that admits
                        # the xsi namespace (wild042.n1).
                        invalidNil = xsi.invalid_xsi_nil_value(value)
                        if invalidNil is not None:
                            type(self)._report_error(
                                f"xsi:nil value '{invalidNil}' is not a valid boolean",
                                code="nil",
                                element=type(self).__name__,
                            )
                    setattr(self, displayKey, value)
                    usedAttributes.append(displayKey)
                    self._attribs_[displayKey] = value
            for name in self.descAttributeNames():
                descriptor = self.descAttributes()[name]
                matchName = self._instance_name_of(descriptor, is_attribute=True)
                # Legacy mode: a namespaced instance attribute arrives
                # as ElementTree's Clark key; it binds the declared use
                # whose expanded name it names (a reference site takes
                # the expanded name of the declaration it points at),
                # so an instance ``xml:lang="en"`` reaches a declared
                # ``xml:lang`` use instead of reporting undeclared.
                # Attributes in no namespace keep the plain local-name
                # match. Strict mode already matches by expanded name.
                instanceKey = None
                if matchName and "{" not in matchName:
                    expander = getattr(descriptor, "expandedInstanceName", None)
                    expanded = None
                    if expander is not None:
                        try:
                            expanded = expander(is_attribute=True, parser=type(self)._parserHost())
                        except Exception:
                            expanded = None
                    if expanded and "{" in expanded and expanded in elementTag.attrib:
                        instanceKey = expanded
                if instanceKey is None and matchName in elementTag.attrib:
                    instanceKey = matchName
                if instanceKey is None:
                    continue
                # Bind through the declaration's own descriptor: a
                # subclass element sharing the name must not capture
                # the value (and a plain setattr would find it first
                # in the MRO).
                with source_location(elementTag, attribute=instanceKey):
                    descriptor.__set__(self, elementTag.attrib[instanceKey])
                # An xsi-namespace declaration was already consumed by
                # the pass above under its display spelling; bookkeep
                # it under that key so the attribute is not counted
                # twice in ``checkAttributes``.
                if namespace_of(instanceKey) == xsi.XSI_NAMESPACE:
                    usedAttributes.append(xsi.xsi_attr_key(instanceKey))
                else:
                    usedAttributes.append(instanceKey)
                self._attribs_[instanceKey] = elementTag.attrib[instanceKey]
                if occurrence_capture_active():
                    # ``__set__`` resolved the same type and stored the
                    # converted value already, so neither lookup can fail
                    # here after a successful assignment.
                    capture_attribute_occurrence(
                        elementTag,
                        instanceKey,
                        governing_declaration=descriptor,
                        actual_type=descriptor.getType(),
                        value=descriptor.__get__(self, type(self)),
                        validation_attempted="full",
                    )
            # Attribute wildcard (xs:anyAttribute) pass-through. In legacy
            # namespace mode every undeclared attribute is accepted raw; in
            # strict mode the type's effective wildcard must admit the
            # attribute's namespace, and ``processContents`` decides whether
            # a global declaration is required. An attribute the wildcard
            # rejects is reported (``wildcard-namespace``) and remembered so
            # ``checkAttributes`` does not add a redundant warning.
            if getattr(self, "hasWildcardAttributes_", False):
                cls = type(self)
                strict = getattr(_mode_for(cls), "namespaces", "legacy") == "strict"
                targetNamespace = getattr(cls, "_targetNamespace_", None) if strict else None
                parser = cls._parserHost()
                defined = _defined_declaration_names(parser, "attribute") if strict else None
                rejected: set[str] = set()
                skipped: set[str] = set()
                for attr, value in elementTag.attrib.items():
                    if "xmlns" in attr or xsi.is_builtin_xsi_attribute(attr):
                        continue
                    if attr in usedAttributes:
                        continue
                    if strict:
                        spec = getattr(cls, "effectiveAttributeWildcard_", None)
                        if spec is None:
                            # A class built before the effective wildcard
                            # was stamped: fall back to the collected specs.
                            specs = self._wildcard_attribute_specs(self)
                            spec = self._wildcard_match(specs, attr, targetNamespace, defined)
                        if spec is None:
                            continue
                        if not spec.allows_name(attr, targetNamespace, defined=defined):
                            cls._report_error(
                                f"attribute '{local_name(attr)}' is not allowed "
                                "by the attribute wildcard",
                                code="wildcard-namespace",
                                element=cls.__name__,
                                location=_source_location(elementTag, attribute=attr),
                            )
                            if occurrence_capture_active():
                                capture_attribute_occurrence(
                                    elementTag,
                                    attr,
                                    value=value,
                                    wildcard=spec,
                                    validation_attempted="none",
                                )
                            rejected.add(attr)
                            continue
                        if spec.process_contents == "skip":
                            # A skip-wildcard attribute is accepted but
                            # never validated; it is recorded so
                            # identity-constraint fields do not see it
                            # (XSD 1.1 §3.3.4.2, idZ015).
                            skipped.add(attr)
                            if occurrence_capture_active():
                                capture_attribute_occurrence(
                                    elementTag,
                                    attr,
                                    value=value,
                                    wildcard=spec,
                                    validation_attempted="none",
                                )
                        elif not self._checkWildcardAttribute(
                            attr, value, spec, parser, elementTag=elementTag
                        ):
                            continue
                    elif occurrence_capture_active():
                        # Legacy mode admits undeclared attributes raw;
                        # the wildcard configuration was not consulted.
                        capture_attribute_occurrence(
                            elementTag,
                            attr,
                            value=value,
                            validation_attempted="none",
                        )
                    self._attribs_[attr] = value
                    usedAttributes.append(attr)
                if rejected:
                    self._wildcardRejectedAttributes_ = rejected
                if skipped:
                    self._wildcardSkipAttributes_ = skipped
        return usedAttributes

    @classmethod
    def addElementsTo(cls, instance, elementTag):
        """Checks order on the child elements, with different functions
        for ``sequence``, ``choice``, and ``all``.

        Iterates through all the elements specified in the class of the
        schema, and matches these elements with the elements from the
        xml. Redirects elements that are primitive types (integer,
        double, string, and so on) to another function. Calls
        ``makeInstanceFromTag()`` on all the children.

        Children may also match as ``substitutionGroup`` members of a
        declared element: a member element is parsed with its own type
        wherever its head element is declared, unless the head blocks
        substitution.

        - ``instance`` - the instance of ``cls`` that is having
          elements added to it.

        - ``elementTag`` - the xml element that corresponds to ``cls``
        """
        subElements = list(elementTag)

        elemDescriptors = instance._getElements()

        # No early return on childless elements: the order checkers
        # still run with an empty child list so that required content
        # (e.g. a choice with minOccurs=1) is reported when absent.

        # Substitution-group dispatch: member xml children may appear
        # wherever their head element is declared.
        substitutionGroups = cls._schemaSubstitutionGroups(elemDescriptors)
        declaredByName = {descriptor.name: descriptor for descriptor in elemDescriptors}
        declaredByExpanded = {
            getattr(descriptor, "expandedName", None): descriptor for descriptor in elemDescriptors
        }
        memberHeadMap: dict[str, str] = {}
        memberToHeads: dict[str, set[str]] = {}
        for headName, members in substitutionGroups.items():
            headDescriptor = declaredByName.get(headName) or declaredByExpanded.get(headName)
            if headDescriptor is not None and not _is_substitution_head(headDescriptor):
                # A *local* declaration that shares a global head's name is
                # not that head, so its members are not admissible where the
                # local declaration is used (MS elemZ021b/f/g, elemZ023).
                continue
            headMatch = (
                cls._instance_name_of(headDescriptor) if headDescriptor is not None else headName
            )
            for member in members:
                memberName = cls._instance_name_of(member)
                if memberName is None:
                    continue
                memberHeadMap.setdefault(memberName, headMatch)
                memberToHeads.setdefault(memberName, set()).add(headMatch)
        # XSD 1.1 lets one member belong to several substitution groups, so
        # a single member->head map cannot represent the admission relation.
        # Precompute each member's transitive head set for the matcher.
        memberHeadSets: dict[str, frozenset[str]] = {}
        for memberName, heads in memberToHeads.items():
            seen: set[str] = set()
            stack = list(heads)
            while stack:
                head = stack.pop()
                if head is None or head in seen or head == memberName:
                    continue
                seen.add(head)
                stack.extend(memberToHeads.get(head, ()))
            memberHeadSets[memberName] = frozenset(seen)

        # Wildcard (xs:any) constraints live in the compiled model as
        # "any" particles, so order and occurrence are checked for
        # wildcard content like any other content. The pre-filter below
        # only applies when the model could not be compiled (the legacy
        # order checkers must not see wildcard children).
        hasWildcard = getattr(instance, "hasWildcardElements_", False)
        strictNamespaces = getattr(_mode_for(cls), "namespaces", "legacy") == "strict"
        wildcardSpecs = cls._wildcard_element_specs(instance) if hasWildcard else []
        targetNamespace = getattr(cls, "_targetNamespace_", None)
        definedElements = (
            _defined_declaration_names(cls._parserHost(), "element")
            if hasWildcard and strictNamespaces
            else None
        )

        model = getattr(instance, "_contentModel_", None)
        # The instance model additionally folds in the type's effective
        # open content (XSD 1.1 §3.4.4.3) while the declared model above
        # backs base composition and the schema-phase UPA checks.
        instanceModel = getattr(instance, "_instanceContentModel_", None)
        if instanceModel is not None:
            model = instanceModel
        if model is not None and getattr(cls, "_elementOnly_", False):
            cls._reportStrayCharacters(elementTag, empty=_model_is_empty(model))
        if model is None and hasWildcard:
            declaredNames = {cls._instance_name_of(descriptor) for descriptor in elemDescriptors}
            declaredNames.update(memberHeadMap)
            declaredChildren = []
            for subElement in subElements:
                nodeName = cls._node_name(subElement)
                if nodeName in declaredNames:
                    declaredChildren.append(subElement)
                elif (
                    strictNamespaces
                    and cls._wildcard_match(
                        wildcardSpecs, nodeName, targetNamespace, definedElements
                    )
                    is not None
                ) or not strictNamespaces:
                    continue
                else:
                    declaredChildren.append(subElement)
        else:
            declaredChildren = subElements

        if model is not None:
            complete, leftover, childMatches = match_content_with_open_content(
                model,
                getattr(instance, "_contentModel_", None),
                declaredChildren,
                memberHeadMap,
                name_of=cls._node_name,
                target_namespace=targetNamespace,
                namespace_checked=strictNamespaces,
                defined=definedElements,
                member_heads=memberHeadSets,
            )
        else:
            complete, leftover, childMatches = False, None, []
        # The particle that admitted each declared child. Binding uses
        # these records so a child accepted by a particular wildcard is
        # bound (and validated) through that wildcard.
        admittedBy = {match.position: match.particle for match in childMatches}

        if model is None or not complete:
            sOrC = getattr(elemDescriptors[0], "sOrC", None) if elemDescriptors else None

            if sOrC == "sequence":
                cls.checkElementOrderInSequence(elemDescriptors, declaredChildren, memberHeadMap)

            elif sOrC == "choice":
                cls.checkElementOrderInChoice(elemDescriptors, declaredChildren, memberHeadMap)

            elif sOrC == "all":
                cls.checkElementOrderInAll(elemDescriptors, declaredChildren, memberHeadMap)

            if model is not None and leftover:
                # The compiled model rejected some children the legacy
                # checkers do not cover (a closed model must consume
                # every child).
                declared = particle_names(model)

                def exceeds_wildcard(node_name: str) -> bool:
                    """True when a wildcard admits the name but the model
                    still refused it: the wildcard's occurrence limits
                    are exhausted."""
                    if not hasWildcard:
                        return False
                    if not strictNamespaces:
                        return True
                    return (
                        cls._wildcard_match(
                            wildcardSpecs, node_name, targetNamespace, definedElements
                        )
                        is not None
                    )

                for subElement in leftover:
                    subElementName = cls._node_name(subElement)
                    head = memberHeadMap.get(subElementName, subElementName)
                    if head in declared:
                        cls._report_error(
                            f"element '{subElementName}' is not allowed in this "
                            "position in the content model",
                            code="order",
                            element=cls.__name__,
                            location=_source_location(subElement),
                        )
                    elif exceeds_wildcard(subElementName):
                        cls._report_error(
                            f"element '{subElementName}' exceeds the occurrence "
                            "limits of the wildcard that allows it",
                            code="order",
                            element=cls.__name__,
                            location=_source_location(subElement),
                        )
                    else:
                        cls._report_error(
                            f"element '{subElementName}' is not declared in the "
                            "content model and no wildcard allows it",
                            code="unexpected-element",
                            element=cls.__name__,
                            location=_source_location(subElement),
                        )

            # A required particle is genuinely unmet when the best match
            # consumed nothing (or there was nothing to consume): the
            # model admitted no satisfying path. A static check on a
            # partially-matched model would flag particles that the
            # matching did satisfy, so it is skipped there.
            if model is not None and not complete:
                stalled = not leftover or leftover == declaredChildren
                missing = first_required_name(model) if stalled else None
                if missing is not None:
                    cls._report_error(
                        f"the content model requires element '{missing}', "
                        "which is missing from the xml",
                        code="occurrence-min",
                        element=cls.__name__,
                        details={"expected": missing},
                    )
                elif stalled and _requires_unsatisfiable_content(model):
                    cls._report_error(
                        "the content model requires element content that is missing from the xml",
                        code="occurrence-min",
                        element=cls.__name__,
                    )

        # Children are matched (and recorded) in document order so the
        # instance tree preserves the xml's layout. Several uses of one
        # declaration (for example repeated group references) are
        # consumed in declaration order, and when a declaration repeats
        # every occurrence aggregates into one accessor list.
        descriptorQueues: dict[str, list] = {}
        for descriptor in elemDescriptors:
            descriptorQueues.setdefault(cls._instance_name_of(descriptor), []).append(descriptor)
        descriptorUses: dict[str, int] = {}

        for elementIndex, subElement in enumerate(subElements):
            subElementName = cls._node_name(subElement)
            admitted = admittedBy.get(elementIndex)
            if admitted is not None and admitted.kind == "any" and admitted.spec is not None:
                # The model admitted the child through this wildcard
                # particle. Bind it through that particle even when a
                # declaration with the same name exists elsewhere in the
                # model: position decides, not the name.
                cls._bindWildcardChild(instance, subElement, admitted.spec, memberHeadMap)
                continue

            matched = False
            queue = descriptorQueues.get(subElementName)
            if queue:
                matched = True
                used = descriptorUses.get(subElementName, 0)
                bindingDescriptor = queue[min(used, len(queue) - 1)]
                descriptorUses[subElementName] = used + 1
                descriptor = bindingDescriptor
                if (
                    admitted is not None
                    and admitted.kind == "element"
                    and admitted.descriptor is not None
                    and admitted.descriptor is not bindingDescriptor
                ):
                    # The particle that consumed the child carries its
                    # own declaration (a repeated declaration, or a
                    # group's per-use copy): validate through it while
                    # the accessor slot stays with the class descriptor.
                    descriptor = admitted.descriptor
                repeated = len(queue) > 1 or any(item.isList() for item in queue)
                if descriptor.isAbstract():
                    cls._report_error(
                        f"element '{subElementName}' is declared abstract; "
                        "only its substitution group members may appear in the xml",
                        code="abstract-element",
                        element=cls.__name__,
                    )
                subElCls = cls._classForChild(descriptor, subElement)
                if subElCls is None:
                    cls._report_error(
                        "no type in the schema corresponds to the type "
                        f"stated in the '{subElementName}' element",
                        code="unknown-type",
                        element=cls.__name__,
                    )
                    if _mode_for(cls).unresolved_type == "generic":
                        subInstance = cls.makeGenericInstance(subElement)
                        cls._bindTail(subInstance, subElement)
                        instance._children_.append(subInstance)
                else:
                    cls._addChildInstance(
                        instance,
                        subElement,
                        subElCls,
                        descriptor,
                        aggregate=repeated,
                        leader=queue[0],
                        binding=bindingDescriptor,
                    )

            if not matched and substitutionGroups:
                matched = cls._addSubstitutionMember(instance, subElement, elemDescriptors)

            if not matched:
                wildcardSpec = None
                if admitted is not None and admitted.kind == "any" and admitted.spec is not None:
                    wildcardSpec = admitted.spec
                elif hasWildcard:
                    if strictNamespaces:
                        wildcardSpec = cls._wildcard_match(
                            wildcardSpecs, subElementName, targetNamespace, definedElements
                        )
                    else:
                        wildcardSpec = WildcardSpec()
                if wildcardSpec is not None:
                    cls._bindWildcardChild(instance, subElement, wildcardSpec, memberHeadMap)
                elif _mode_for(cls).undeclared_content == "generic":
                    subInstance = cls.makeGenericInstance(subElement)
                    cls._bindTail(subInstance, subElement)
                    instance._children_.append(subInstance)
        return instance

    @classmethod
    def _resolveXsiTypeName(cls, subElement, value: str, host) -> str | None:
        """Resolves a lexical ``xsi:type`` QName against the instance scope.

        In ``legacy`` namespace mode the raw value is returned unchanged.
        In ``strict`` mode the value is expanded through the instance
        namespace context; an unbound prefix is reported as
        ``unknown-namespace-prefix`` and ``None`` is returned so the
        caller keeps the declared type.
        """
        mode = getattr(host, "mode", None)
        if getattr(mode, "namespaces", "legacy") != "strict":
            return value
        context = getattr(host, "namespaceContext", None)
        if context is None:
            return value
        try:
            return context.resolve(subElement, value)
        except NamespaceError as exc:
            cls._report_error(str(exc), code="unknown-namespace-prefix", element=cls.__name__)
            return None

    @classmethod
    def _ctaContextNode(cls, elementTag):
        """Returns the element node a CTA test is evaluated against.

        An element's XSD 1.1 inherited attributes (``inheritable="true"``
        uses on ancestors, §3.4.2.5) are part of the attribute context a
        conditional type assignment test sees, but they are not on the
        raw instance element. This builds a shallow copy carrying the
        ancestor-contributed attributes, with the element's own
        attributes taking precedence. With no inherited attributes the
        node is returned unchanged.
        """
        parser = cls._parserHost()
        parents = getattr(parser, "_elementParents", None) if parser is not None else None
        if not parents:
            return elementTag
        element_types = getattr(parser, "_elementTypes", None) or {}
        inherited: dict[str, str] = {}
        chain = []
        ancestor = parents.get(id(elementTag))
        while ancestor is not None:
            chain.append(ancestor)
            ancestor = parents.get(id(ancestor))
        # Farthest-first so a nearer ancestor's inheritable value wins.
        for node in reversed(chain):
            names = _inheritable_attribute_names(element_types.get(id(node)))
            if not names:
                continue
            for name, value in node.attrib.items():
                if name in names:
                    inherited[name] = value
        if not inherited:
            return elementTag
        merged = dict(inherited)
        merged.update(elementTag.attrib)
        return ElementTree.Element(elementTag.tag, merged)

    @classmethod
    def _conditionalType(cls, descriptor, declared, subElement):
        """Applies XSD 1.1 conditional type assignment for one element.

        Evaluates the declaration's type alternatives (``xs:alternative``)
        against the element's attribute context and returns the first
        matching alternative's type. The declared type governs when no
        alternative matches or the declaration has none. An alternative
        whose type is ``xs:error`` is reported (``alternative-error``) and
        the declared type is kept so the tree still binds. Must not be
        called when an ``xsi:type`` is present: ``xsi:type`` takes
        precedence (XSD 1.1 §3.3.4.1).
        """
        from pyxsd.alternatives import ERROR_TYPE, select_alternative_type

        context = cls._ctaContextNode(subElement)
        selected = select_alternative_type(descriptor, context, cls._parserHost())
        if selected is None:
            return declared
        if selected is ERROR_TYPE:
            cls._report_error(
                f"element '{cls._node_name(subElement)}' selects the xs:error type, "
                "whose value space is empty, so it cannot be valid",
                code="alternative-error",
                element=cls.__name__,
            )
            return declared
        return selected

    @classmethod
    @source_scoped(2, "subElement")
    def _classForChild(cls, descriptor, subElement):
        """Resolves the class used to build one matched child element.

        Uses the declared type by default; ``xsi:type`` on the xml
        element dispatches to another schema type. Unresolvable
        ``xsi:type`` values are recorded on the validation report and
        the declared type is kept. Returns ``None`` when no type can
        be resolved.

        An element reference with no recorded target declaration has no
        declaration for an ``xsi:type`` override to refine: the override
        cannot make the occurrence valid, so it is not dispatched. The
        caller reports the unknown type and drops the occurrence. A
        reference whose target exists but whose declared type does not
        resolve still reaches the dispatch: ``is_valid_xsi_type``
        deliberately accepts a ``None`` declared type, and the override
        supplies the type the declaration could not.
        """
        if (
            descriptor is not None
            and getattr(descriptor, "isElementRef", False)
            and descriptor._referredElement() is None
        ):
            return None
        subElCls = descriptor.getType() if descriptor is not None else None
        xsiTypeName = xsi.xsi_type_name(subElement)
        if xsiTypeName is None:
            return cls._conditionalType(descriptor, subElCls, subElement)
        host = cls._parserHost()
        resolvedName = cls._resolveXsiTypeName(subElement, xsiTypeName, host)
        if resolvedName is None:
            return subElCls
        resolved = ElementRepresentative.typeFromName(resolvedName, host, warn=False)
        if resolved is not None:
            blocked = combinedBlock(
                descriptor.getBlock() if descriptor is not None else None,
                subElCls,
            )
            reason = is_valid_xsi_type(resolved, subElCls, blocked)
            if reason is not None:
                cls._report_error(
                    derivationMessage(resolved, subElCls, reason),
                    code="xsi-type",
                    element=cls.__name__,
                )
                return subElCls
            logger.debug(
                "Element %r dispatched via xsi:type to %s", subElement.tag, resolved.__name__
            )
            return resolved
        cls._report_error(
            f"xsi:type '{xsiTypeName}' on element "
            f"'{subElement.tag.split('}')[-1]}' does not correspond to a "
            "type in the schema",
            code="xsi-type",
            element=cls.__name__,
        )
        return subElCls

    @classmethod
    @source_scoped(2, "subElement")
    def _addChildInstance(
        cls,
        instance,
        subElement,
        subElCls,
        descriptor,
        *,
        aggregate=False,
        leader=None,
        binding=None,
        substitution_group_head=None,
        wildcard=None,
    ):
        """Builds and stores the instance for one matched child element.

        Handles ``xsi:nil`` (nillable elements carry no content to
        validate), ``fixed`` value checking on simple content, and the
        primitive/complex split. Appends the built instance to the
        parent's ``_children_`` and, for primitive content, exposes it
        as an instance attribute. ``aggregate`` is true when the
        declaration occurs in more than one particle of the effective
        model; ``leader`` is the first descriptor for the declaration,
        which owns the accessor and storage slot in that case.
        ``binding`` is the class descriptor that owns the accessor slot
        when it differs from ``descriptor`` (the validating declaration
        carried by the matched particle); it defaults to ``descriptor``.
        """
        subElementName = cls._node_name(subElement)
        nilled = xsi.xsi_nil_is_true(subElement)
        if xsi.xsi_nil_declared(subElement) and not descriptor.isNillable():
            cls._report_error(
                f"element '{subElementName}' carries xsi:nil but its declaration is not nillable",
                code="nil",
                element=cls.__name__,
            )
            nilled = False
        if nilled and descriptor.getFixed() is not None:
            cls._report_error(
                f"element '{subElementName}' is marked nil but its declaration has a fixed value",
                code="nil",
                element=cls.__name__,
            )

        if aggregate and leader is not None:
            storage = leader
        elif binding is not None:
            storage = binding
        else:
            storage = descriptor
        accessor, descriptorBound = cls._childAccessor(instance, storage, subElement)

        # A child declaration that resolved to no type at all is the
        # ur-type (XSD 1.1 §3.3.2), exactly like the root-level
        # mapping in ``pyxsd.instance_binding``: mixed content and any
        # attributes are admitted, and children bind through the lax
        # wildcard. Nilled elements keep the generic class — a nilled
        # instance carries no content to bind.
        if subElCls is SchemaBase and not nilled:
            subElCls = AnyType

        # for elements with primitive types
        contentKind = getattr(subElCls, "_contentKind_", None)
        isAnyType = subElCls is AnyType
        isComplex = isAnyType or (
            contentKind == "complex"
            if contentKind is not None
            else issubclass(subElCls, SchemaBase)
        )
        if nilled and isComplex:
            # A nilled element carries no content to validate: the
            # emptiness rule is checked, declared attributes are still
            # validated, and an empty shell is bound.
            cls._checkNilContent(subElement, subElementName)
            subInstance = cls._nilledInstance(subElCls, subElement, subElementName)
            subInstance._descriptor_ = descriptor
            subInstance._nil_ = True
            cls._bindTail(subInstance, subElement)
            instance._children_.append(subInstance)
            if occurrence_capture_active():
                capture_element_occurrence(
                    subElement,
                    xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                    governing_declaration=descriptor,
                    actual_type=subElCls,
                    nilled=nilled,
                    validation_attempted="full",
                    wildcard=wildcard,
                    substitution_group_head=substitution_group_head,
                    repeated=aggregate,
                    bound=subInstance,
                )
            return None
        if not isComplex:
            if nilled:
                subInstance = cls._nilPrimitive(subElCls, subElement, subElementName)
            else:
                cls._checkPrimitiveElementAttributes(subElement, subElementName)
                subInstance = cls._primitiveForElement(subElCls, subElement, descriptor)
            if subInstance is not None:
                # invalid values are skipped; the error is
                # already in the report
                subInstance._name_ = subElementName
                # Identity constraints are checked against this
                # descriptor after the tree is fully bound.
                subInstance._descriptor_ = descriptor
                subInstance._nil_ = nilled
                cls._bindTail(subInstance, subElement)
                instance._children_.append(subInstance)
                if descriptorBound:
                    bound = getattr(type(instance), accessor, None)
                    if storage.getType() is None:
                        # The declaration has no type of its own: the
                        # occurrence was validated through the
                        # ``xsi:type``-selected class, and there is no
                        # declared type for ``bind`` to check the value
                        # against. Store it in the descriptor's slot
                        # directly, preserving the aggregate slot.
                        key = storage._storageKey()
                        if aggregate:
                            instance.__dict__.setdefault(key, []).append(subInstance)
                        else:
                            instance.__dict__[key] = subInstance
                    elif aggregate:
                        # Several particles use this declaration: every
                        # occurrence aggregates through the leader's slot.
                        storage.bind(instance, subInstance, append=True)
                    elif bound is storage:
                        setattr(instance, accessor, subInstance)
                    elif bound is None:
                        # A substitution-group member descriptor is not a
                        # class attribute; store it plainly like the
                        # historical setattr did.
                        instance.__dict__[accessor] = subInstance
                    else:
                        # Another declaration shadows the accessor in a
                        # subclass; store through the declaring
                        # descriptor itself.
                        storage.bind(instance, subInstance)
                else:
                    instance.__dict__[accessor] = subInstance
                if not nilled:
                    cls._checkFixedElement(descriptor, subElCls, subInstance, subElementName)
                    # Mixin validation hook on the bare simple-typed
                    # element's successfully constructed value, after
                    # base validation (lexical and fixed). Fires only
                    # when the bound instance is of the declared
                    # (mixin-carrying) type class, so a raw
                    # invalid-value fallback — bound as a plain
                    # ``AnySimpleType`` — is skipped; a builtin class
                    # carries no hook and costs one ``getattr``.
                    if isinstance(subInstance, subElCls):
                        run_validation_hooks(subInstance)
            if occurrence_capture_active():
                capture_element_occurrence(
                    subElement,
                    xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                    governing_declaration=descriptor,
                    actual_type=subElCls,
                    nilled=nilled,
                    validation_attempted="full",
                    wildcard=wildcard,
                    substitution_group_head=substitution_group_head,
                    repeated=aggregate,
                    bound=subInstance,
                )
            return None

        forcedText = None
        if isAnyType:
            # The ur-type is mixed content plus a lax ``##any`` wildcard;
            # an anyType-typed child may carry child elements (MS
            # isDefault072, errC007). Build it through the lax wildcard
            # instead of the primitive path, which would reject children.
            subInstance = cls._anyTypeChildInstance(subElCls, subElement)
        else:
            if subElement.text is None and not list(subElement):
                forcedText = descriptor.getDefault()
                if forcedText is None:
                    forcedText = descriptor.getFixed()
            subInstance = subElCls.makeInstanceFromTag(subElement, forcedText)
        subInstance._name_ = subElementName
        subInstance._descriptor_ = descriptor
        subInstance._nil_ = nilled
        cls._bindTail(subInstance, subElement)
        instance._children_.append(subInstance)
        if occurrence_capture_active():
            capture_element_occurrence(
                subElement,
                xsi_type_namespaces=_annotation_namespaces(cls, subElement),
                governing_declaration=descriptor,
                actual_type=subElCls,
                nilled=nilled,
                validation_attempted="full",
                wildcard=wildcard,
                substitution_group_head=substitution_group_head,
                repeated=aggregate,
                bound=subInstance,
            )
        if (
            not nilled
            and getattr(subElCls, "_simpleContentType_", None) is not None
            and getattr(subInstance, "_value_", None) is not None
        ):
            # Simple-content complex types carry a scalar value whose
            # fixed declaration constrains it like a primitive's.
            cls._checkFixedElement(descriptor, subElCls, subInstance, subElementName)
        elif not nilled and getattr(subElCls, "_simpleContentType_", None) is None:
            # Mixed-content and ur-type elements carry their character
            # content as the value the fixed declaration constrains.
            cls._checkElementValueConstraint(descriptor, subElCls, subInstance, subElementName)
        return None

    @classmethod
    def _childAccessor(cls, instance, descriptor, subElement):
        """Returns the Python attribute name for a matched child.

        The base name is the declaration's local name, which is also the
        descriptor's bound name (so ``setattr`` reaches the descriptor).
        A descriptor aliased at class-build time (element/attribute name
        collision) binds through its alias instead. In strict namespace
        mode two declarations that share a local name but differ in
        namespace would collide; the second is exposed as
        ``local_prefix`` (using the instance's in-scope prefix, or a
        numeric suffix when the namespace is the default). Returns
        ``(name, descriptor_bound)``.
        """
        base = getattr(descriptor, "name", None) or subElement.tag.split("}")[-1]
        if getattr(descriptor, "_aliased_", False):
            # The descriptor was re-keyed at class-build time because
            # an attribute took the natural accessor (element/attribute
            # name collision); ``setattr`` must target the alias so the
            # value reaches the element descriptor.
            return getattr(descriptor, "bindingKey", base), True
        if getattr(_mode_for(cls), "namespaces", "legacy") != "strict":
            return base, True
        used = instance.__dict__.setdefault("_childAccessors_", {})
        uri = getattr(descriptor, "getNamespace", lambda: None)()
        previous = used.get(base)
        if previous is None or previous == uri:
            used[base] = uri
            return base, True
        prefix = ""
        parser = cls._parserHost()
        context = getattr(parser, "namespaceContext", None)
        if context is not None:
            try:
                prefix = context.prefix_for(subElement, uri) or ""
            except Exception:
                prefix = ""
        accessor = f"{base}_{prefix}" if prefix else f"{base}_{len(used)}"
        used[accessor] = uri
        return accessor, False

    @classmethod
    def _checkPrimitiveElementAttributes(cls, subElement, subElementName):
        """Rejects undeclared attributes on a simple-typed element.

        A simple type has no attribute uses and no attribute wildcard, so
        any attribute other than the schema-instance bookkeeping
        (``xsi:*``), a namespace declaration, or an explicitly admitted
        ``xml:*`` is invalid (open035.n2). ``xml:*`` is *not* admitted
        automatically — only a complex type with a matching wildcard or an
        explicit use accepts it (open045) — and the ``xmlns`` spellings are
        namespace declarations, never instance attributes.
        """
        if occurrence_capture_active():
            capture_remaining_attributes(subElement)
        for attr in subElement.attrib:
            if "xmlns" in attr:
                continue
            if xsi.is_builtin_xsi_attribute(attr):
                continue
            cls._report_error(
                f"attribute '{xsi.xsi_attr_key(attr)}' is not declared in the "
                "schema and was not parsed",
                code="unexpected-attribute",
                element=subElementName,
                location=_source_location(subElement, attribute=attr),
            )

    @classmethod
    def _primitiveForElement(cls, subElCls, subElement, descriptor):
        """Builds a typed instance for a primitive-typed child element.

        An empty element (no text, no children) takes its declared
        ``default`` value, or its ``fixed`` value when there is no
        default; otherwise the lexical content is validated normally
        (see ``primitiveValueFor``). Invalid values yield ``None``
        with the error already on the validation report.
        """
        emptyContent = subElement.text is None and not list(subElement)
        if emptyContent:
            forced = descriptor.getDefault()
            if forced is None:
                forced = descriptor.getFixed()
            if forced is not None:
                return cls._valueForcedPrimitive(subElCls, subElement, forced, "default")
        return cls.primitiveValueFor(subElCls, subElement)

    @classmethod
    def _valueForcedPrimitive(cls, subElCls, subElement, forcedValue, code):
        """Builds a typed instance for a forced (default/fixed) value.

        The forced value must be valid for the element's type; a
        violation is a schema problem and is recorded with the given
        report code (``default`` or ``fixed-element``).
        """
        try:
            with qname_context(cls._qname_bindings(subElement)):
                instance = subElCls(forcedValue)
        except (TypeError, ValueError) as e:
            cls._report_error(
                f"the forced value {forcedValue!r} of the "
                f"'{subElement.tag.split('}')[-1]}' element is not valid "
                f"for its type: {e}",
                code=getattr(e, "code", code),
                element=cls.__name__,
                constraint=getattr(e, "constraint", None),
            )
            return None
        instance._attribs_ = {
            xsi.xsi_attr_key(key): value for key, value in subElement.attrib.items()
        }
        instance._value_ = None
        instance._children_ = list(subElement)
        return instance

    @classmethod
    def _checkNilContent(cls, subElement, subElementName):
        """Enforces the nil emptiness rule with code ``nil``.

        An element carrying ``xsi:nil="true"`` may have attributes but
        no character or element content; whitespace counts as character
        content. The offending content itself is never bound.
        """
        kind = nil_content_kind(subElement)
        if kind == "elements":
            cls._report_error(
                f"element '{subElementName}' is marked nil but contains child elements",
                code="nil",
                element=cls.__name__,
            )
        elif kind == "characters":
            cls._report_error(
                f"element '{subElementName}' is marked nil but contains character content",
                code="nil",
                element=cls.__name__,
            )
        return None

    @classmethod
    def _nilledInstance(cls, subElCls, subElement, subElementName):
        """Builds an attribute-validated empty shell for a nilled element.

        Declared attributes (required, prohibited, fixed, defaults) are
        checked exactly as they would be for a non-nilled element; the
        content model and value validation are skipped, because a
        nilled element has no content.
        """
        unvalidated = getattr(subElCls, "_unvalidated", None)
        # Simple-content classes are datatype subclasses whose
        # constructor demands a lexical value; a bare shell skips it.
        subInstance = unvalidated() if unvalidated is not None else subElCls()
        subInstance._name_ = subElementName
        subElCls.addAttributesTo(subInstance, subElement)
        subInstance._value_ = None
        subInstance._children_ = []
        return subInstance

    @classmethod
    def _nilPrimitive(cls, subElCls, subElement, subElementName):
        """Builds an unvalidated instance for a nillable primitive element.

        A nillable element may carry no content, so no lexical form is
        available; the bare instance keeps the raw attributes (which
        include ``xsi:nil``) for the writers. Content on a nilled
        element is reported (code ``nil``) and not bound.
        """
        try:
            subInstance = subElCls._unvalidated()
        except Exception:
            cls._report_error(
                f"could not build a nil instance for the '{subElementName}' element",
                code="value",
                element=cls.__name__,
            )
            return None
        cls._checkNilContent(subElement, subElementName)
        subInstance._attribs_ = {
            xsi.xsi_attr_key(key): value for key, value in subElement.attrib.items()
        }
        subInstance._value_ = None
        subInstance._children_ = []
        return subInstance

    @classmethod
    def _checkElementValueConstraint(cls, descriptor, subElCls, subInstance, subElementName):
        """Enforces an element declaration's ``fixed`` against content.

        For a complex type whose content is mixed — or the ur-type
        stand-in of an untyped declaration — the value constraint
        applies to the element's character content. A value constraint
        on an element-only content model does not apply (its legality is
        a schema-phase question). When the element carries element
        children the character content is not a single value, so the
        constraint cannot be satisfied (SUN valueConstraint00701m1).
        """
        fixed = descriptor.getFixed()
        if fixed is None:
            return None
        if getattr(subElCls, "_elementOnly_", False):
            return None
        if getattr(subInstance, "_children_", None):
            cls._report_error(
                f"element '{subElementName}' has element children and cannot "
                f"satisfy its fixed value {fixed!r}",
                code="fixed-element",
                element=cls.__name__,
            )
            return None
        if not subInstance._value_:
            # Empty (or whitespace-only) content takes the fixed value; it
            # is supplied, not compared (MS isDefault073/076).
            return None
        content = " ".join(subInstance._value_)
        if " ".join(content.split()) != " ".join(str(fixed).split()):
            cls._report_error(
                f"element '{subElementName}' has a value that conflicts "
                f"with its fixed value {fixed!r}",
                code="fixed-element",
                element=cls.__name__,
            )
        return None

    @classmethod
    def _checkFixedElement(cls, descriptor, subElCls, subInstance, subElementName):
        """Validates a primitive element's value against ``fixed``."""
        fixed = descriptor.getFixed()
        if fixed is None:
            return None
        try:
            fixedInstance = subElCls(fixed)
        except Exception:
            cls._report_error(
                f"fixed value {fixed!r} of element '{subElementName}' is not valid for its type",
                code="fixed-element",
                element=cls.__name__,
            )
            return None
        if xsd_value_key(subInstance) != xsd_value_key(fixedInstance):
            cls._report_error(
                f"element '{subElementName}' has a value that conflicts "
                f"with its fixed value {fixed!r}",
                code="fixed-element",
                element=cls.__name__,
            )
        return None

    @classmethod
    @source_scoped(2, "subElement")
    def _addSubstitutionMember(cls, instance, subElement, elemDescriptors):
        """Parses a child as a substitution-group member, if it is one.

        Matches the xml child name against the members registered
        under each declared element (the head). Membership is
        transitive, so the members of *every* transitive head of a
        declared element are admissible where that element is declared
        (a member of a member may stand in for the root head). Returns
        True when the child was handled. Members blocked by the head's
        ``block`` attribute are reported and rejected.
        """
        subElementName = cls._node_name(subElement)
        declared: dict[Any, Any] = {}
        declaredExpanded: dict[Any, Any] = {}
        for descriptor in elemDescriptors:
            if not _is_substitution_head(descriptor):
                # A *local* declaration that merely shares a global head's
                # name is not that head, so its substitution-group members
                # are not admissible where the local declaration is used
                # (MS elemZ021b/f/g, elemZ023). Only a global declaration
                # or a reference to one can head a substitution.
                continue
            declared[descriptor.name] = descriptor
            declaredExpanded[getattr(descriptor, "expandedName", None)] = descriptor
        substitutionGroups = cls._schemaSubstitutionGroups(elemDescriptors)
        if not substitutionGroups:
            return False
        for headName in substitutionGroups:
            headDescriptor = declared.get(headName) or declaredExpanded.get(headName)
            if headDescriptor is None:
                continue
            # Transitive member closure of the declared head: the head
            # itself, its direct members, their members, and so on.
            closure: list = []
            frontier = [headName]
            seenHeads = {headName}
            while frontier:
                current = frontier.pop()
                for memberER in substitutionGroups.get(current, ()):
                    closure.append(memberER)
                    nextHead = getattr(memberER, "expandedName", None) or getattr(
                        memberER, "name", None
                    )
                    if nextHead is not None and nextHead not in seenHeads:
                        seenHeads.add(nextHead)
                        frontier.append(nextHead)
            for memberER in closure:
                if cls._instance_name_of(memberER) != subElementName:
                    continue
                if memberER.isAbstract():
                    # An abstract member may itself head further members,
                    # but the abstract declaration cannot appear directly
                    # (subsgroup002.n1).
                    cls._report_error(
                        f"element '{subElementName}' is declared abstract; "
                        "only its substitution group members may appear in the xml",
                        code="abstract-element",
                        element=cls.__name__,
                    )
                block = headDescriptor.getBlock()
                if block and ("substitution" in block.split() or block == "#all"):
                    cls._report_error(
                        f"substitution-group member '{subElementName}' is "
                        f"blocked by head element '{headDescriptor.name}' (block={block!r})",
                        code="blocked",
                        element=cls.__name__,
                    )
                    return False
                if memberER.tagAttributes.get("type"):
                    subElCls = memberER.getType()
                else:
                    subElCls = headDescriptor.getType()
                if subElCls is None:
                    return False
                # XSD 1.1 §3.3.4.3: a member whose type is derived from the
                # head's type by a method named in the head element's
                # ``block`` or in the head type's own ``block`` (or the
                # schema's ``blockDefault``) is excluded from the actual
                # substitution group (MS elemT063/065, SUN
                # disallowedSubst*). The check is on the member's
                # *declared* type, not on any xsi:type override applied
                # below.
                headCls = headDescriptor.getType()
                effectiveBlock = combinedBlock(block, headCls)
                if (
                    headCls is not None
                    and subElCls is not headCls
                    and effectiveBlock
                    and is_validly_derived(subElCls, headCls, effectiveBlock) == "blocked"
                ):
                    cls._report_error(
                        f"substitution-group member '{subElementName}' has a "
                        f"type whose derivation from head element "
                        f"'{headDescriptor.name}' is blocked by block={block!r}",
                        code="blocked",
                        element=cls.__name__,
                    )
                    return False
                # An xsi:type on the member overrides the member's
                # declared type, provided it is validly derived. The
                # override is resolved (and its derivation checked)
                # exactly as for a directly declared element, so an
                # invalid or unresolvable xsi:type is reported instead
                # of silently keeping the declared type. When no
                # xsi:type is present, XSD 1.1 conditional type
                # assignment selects the member's type.
                xsiTypeName = xsi.xsi_type_name(subElement)
                if xsiTypeName is None:
                    subElCls = cls._conditionalType(memberER, subElCls, subElement)
                else:
                    host = cls._parserHost()
                    resolvedName = cls._resolveXsiTypeName(subElement, xsiTypeName, host)
                    if resolvedName is not None:
                        override = ElementRepresentative.typeFromName(
                            resolvedName, host, warn=False
                        )
                        if override is not None:
                            blocked = combinedBlock(memberER.getBlock(), subElCls)
                            reason = is_valid_xsi_type(override, subElCls, blocked)
                            if reason is None:
                                subElCls = override
                            else:
                                cls._report_error(
                                    derivationMessage(override, subElCls, reason),
                                    code="xsi-type",
                                    element=cls.__name__,
                                )
                        else:
                            cls._report_error(
                                f"xsi:type '{xsiTypeName}' on element "
                                f"'{subElementName}' does not correspond to a "
                                "type in the schema",
                                code="xsi-type",
                                element=cls.__name__,
                            )
                # The member declaration supplies the value constraints
                # (nillable, default, fixed, identity); the head's
                # particle supplied the occurrence match.
                cls._addChildInstance(
                    instance,
                    subElement,
                    subElCls,
                    memberER,
                    substitution_group_head=getattr(headDescriptor, "expandedName", None)
                    or headDescriptor.name,
                )
                return True
        return False

    @staticmethod
    def _schemaSubstitutionGroups(elemDescriptors):
        """Returns the substitution-group map of the owning schema.

        Used by both the dispatch path and the declared-name
        computation. Overlay classes without ER ancestry get an empty
        map.
        """
        if not elemDescriptors:
            return {}
        try:
            schemaER = elemDescriptors[0].getSchema()
        except Exception:
            return {}
        return getattr(schemaER, "substitutionGroups", None) or {}

    @classmethod
    def addValueTo(cls, instance, elementTag):
        """Checks to see if the tag has a value, and assigns it to the
        element instance if it does.

        Uses the ElementTree function ``.text`` to retrieve this
        information from the tag. A class whose content admits character
        data (mixed content, the ur-type, and generic wildcard
        pass-through) keeps the text verbatim; an element-only class
        strips and splits lines, since its character data is
        insignificant.
        """
        if not elementTag.text:
            return
        if getattr(instance, "_elementOnly_", True) is False:
            # Mixed content keeps the text exactly as parsed, including
            # leading, trailing, and repeated whitespace, which is
            # significant there.
            instance._value_ = [elementTag.text]
            return
        if elementTag.get(f"{{{XML_NS}}}space") == "preserve":
            # ``xml:space="preserve"`` asks the parser to keep the
            # character data exactly, including leading, trailing, and
            # repeated whitespace.  The default path below strips and
            # splits lines, which is only appropriate for element-only
            # content.
            instance._value_ = [elementTag.text]
            return
        instance._value_ = []
        if "\n" in elementTag.text.rstrip("\n"):
            dataEntry = elementTag.text.splitlines()
            for line in dataEntry:
                line = line.strip()
                if line:
                    instance._value_.append(line)
        else:
            stripped = elementTag.text.strip()
            if stripped:
                instance._value_.append(stripped)
        instance._value_ = instance._value_ if instance._value_ else None

    @classmethod
    def _bindTail(cls, subInstance, subElement) -> None:
        """Records the character data that follows a bound child.

        An element's tail is the character data between its end tag and
        the next sibling's start tag; it belongs to the content of the
        parent element. Whenever the source element carries a tail the
        bound instance keeps it verbatim as ``_tail_``, whitespace-only
        tails included, so a mixed-content writer can reproduce the
        document exactly. The recording is unconditional -- it happens
        under element-only parents too, where it is inert -- and a
        source with no tail records nothing, so hand-built transform
        trees and pre-existing bound trees stay indistinguishable.

        - ``subInstance`` - the bound instance for the child element.
        - ``subElement`` - the xml element the instance was built from.
        """
        raw_type = xsi.xsi_type_name(subElement)
        if raw_type is not None:
            subInstance._xsi_type_context_ = (raw_type, dict(cls._qname_bindings(subElement) or {}))
        context = current_context()
        if context is not None and context.provenance is not None:
            context.provenance.bind(subElement, subInstance)
        if subElement.tail is not None:
            subInstance._tail_ = subElement.tail

    @classmethod
    def checkElementOrderInChoice(cls, descriptors, subElements, memberHeadMap):
        """Checks to see that elements in a choice field follow the rules
        of such a field.

        Finds the ``choice`` compositor that owns the descriptors and
        checks the total child count against the choice's own
        ``minOccurs``/``maxOccurs``. Each element in the choice is then
        checked against its own ``maxOccurs`` (``minOccurs`` is not
        applicable to individual branches: any branch may be the one
        that does not appear).

        - ``descriptors`` - the schema-specified elements that make up
          the choice.

        - ``subElements`` - the declared children of an element being
          processed in ``addElementsTo()``.

        - ``memberHeadMap`` - substitution-group member name to head
          name, so member children count toward the head's limits.
        """
        subElementNames = [cls._node_name(elem) for elem in subElements]
        subElementNames = [memberHeadMap.get(name, name) for name in subElementNames]

        choiceER = None
        for descriptor in descriptors:
            parent = getattr(descriptor, "parent", None)
            if parent is not None and parent.__class__.__name__ == "Choice":
                choiceER = parent
                break

        if choiceER is not None:
            minOccurs = choiceER.getMinOccurs()
            maxOccurs = choiceER.getMaxOccurs()
        else:
            # Defensive fallback: derive the limits from the first
            # descriptor (the pre-phase-8 behavior).
            minOccurs = descriptors[0].getMinOccurs()
            maxOccurs = descriptors[0].getMaxOccurs()

        if minOccurs < 0:
            cls._report_warning(
                "the value of 'minOccurs' must be greater than or equal to "
                "zero; continuing with the default value of 1",
                code="schema",
                element=cls.__name__,
            )
            minOccurs = 1

        if maxOccurs < 0:
            cls._report_warning(
                "the value of 'maxOccurs' must be greater than or equal to "
                "zero; continuing with the default value of 1",
                code="schema",
                element=cls.__name__,
            )
            maxOccurs = 1

        if len(subElementNames) < minOccurs:
            cls._report_error(
                "the xml does not contain enough elements for the choice "
                f"(minOccurs is {minOccurs})",
                code="occurrence-min",
                element=cls.__name__,
            )

        elif len(subElementNames) > maxOccurs:
            cls._report_error(
                f"the xml contains too many elements for the choice (maxOccurs is {maxOccurs})",
                code="occurrence-max",
                element=cls.__name__,
            )

        if choiceER is not None:
            for descriptor in descriptors:
                count = subElementNames.count(cls._instance_name_of(descriptor))
                if count > descriptor.getMaxOccurs():
                    cls._report_error(
                        f"element '{descriptor.name}' occurs more times than "
                        f"maxOccurs ({descriptor.getMaxOccurs()}) allows "
                        "within the choice",
                        code="occurrence-max",
                        element=cls.__name__,
                    )

        return None

    @classmethod
    def checkElementOrderInAll(cls, descriptors, subElements, memberHeadMap):
        """Checks the occurrence counts in an ``all`` content model.

        Unlike ``sequence``, ``all`` does not constrain the order of
        children, so each element's occurrence count is checked
        against its ``minOccurs``/``maxOccurs`` limits regardless of
        position. Children that match no declared element are ignored
        here (wildcard pass-through handles them upstream).

        - ``descriptors`` - the schema-specified elements of the
          ``all`` compositor.

        - ``subElements`` - the declared children of an element being
          processed in ``addElementsTo()``.

        - ``memberHeadMap`` - substitution-group member name to head
          name, so member children count toward the head's limits.
        """
        subElementNames = [cls._node_name(elem) for elem in subElements]
        subElementNames = [memberHeadMap.get(name, name) for name in subElementNames]
        for descriptor in descriptors:
            count = subElementNames.count(cls._instance_name_of(descriptor))
            if count < descriptor.getMinOccurs():
                cls._report_error(
                    f"element '{descriptor.name}' occurs fewer times than "
                    f"minOccurs ({descriptor.getMinOccurs()}) requires",
                    code="occurrence-min",
                    element=cls.__name__,
                )
                continue
            if count > descriptor.getMaxOccurs():
                cls._report_error(
                    f"element '{descriptor.name}' occurs more times than "
                    f"maxOccurs ({descriptor.getMaxOccurs()}) allows",
                    code="occurrence-max",
                    element=cls.__name__,
                )

    @classmethod
    def checkElementOrderInSequence(cls, descriptors, subElements, memberHeadMap):
        """Checks the element order in sequence fields to make sure that
        the order specified in the schema is preserved in the xml.

        Records non-fatal issues when a problem is found. Checks
        minOccurs and maxOccurs on each element as well.

        - ``descriptors`` - a list of schema-specified elements that
          define parameters for an element. Called ``descriptors``
          because the program takes advantage of descriptors in Python
          to help check the data. These descriptors are in the Element
          class in element_representatives.

        - ``subElements`` - all of the children of an element that is
          being processed in ``addElementsTo()``. Correspond to
          elements in ``descriptors``.

        - ``memberHeadMap`` - substitution-group member name to head
          name, so member children are validated in place of the head.
        """
        descriptorNames = [cls._instance_name_of(d) for d in descriptors]
        subElementNames = [cls._node_name(elem) for elem in subElements]
        subElementNames = [memberHeadMap.get(name, name) for name in subElementNames]
        for index in range(0, len(descriptors)):
            descriptor = descriptors[index]
            dname = descriptorNames[index]
            displayName = descriptor.name or dname
            count, subElementNames = cls.consume(dname, subElementNames)

            if count == 0:
                if descriptor.getMinOccurs() == 0 and dname not in subElementNames:
                    continue
                cls._report_error(
                    f"order error - expected element '{displayName}' in a different position",
                    code="order",
                    element=cls.__name__,
                )
                continue

            if count < descriptor.getMinOccurs():
                cls._report_error(
                    f"element '{displayName}' occurs fewer times than minOccurs "
                    f"({descriptor.getMinOccurs()}) requires; this may also "
                    "indicate an ordering problem",
                    code="occurrence-min",
                    element=cls.__name__,
                )
                continue

            if count > descriptor.getMaxOccurs():
                cls._report_error(
                    f"element '{displayName}' occurs more times than maxOccurs "
                    f"({descriptor.getMaxOccurs()}) allows",
                    code="occurrence-max",
                    element=cls.__name__,
                )
                continue

    @classmethod
    def consume(cls, dname, subElements):
        """Used to check the number of times an element type in the schema
        is used with the xml elements. Used by
        ``checkElementOrderInSequence()``.

        - ``dname`` - the name of the descriptor that is currently
          being checked.

        - ``subElements`` - the list of subElement names being checked.
        """
        count = 0
        while len(subElements) > 0 and subElements[0] == dname:
            subElements = subElements[1:]
            count += 1

        return count, subElements

    @classmethod
    def primitiveValueFor(cls, subElCls, subElement):
        """Used to check and assign primitive values to an instance.

        Called by ``addElementsTo()``.  NOTE: this method may not work
        correctly for all elements with primitive data types.

        - ``subElCls`` - the schema type class that corresponds to the
          subElement that is being processed.

        - ``subElement`` - the subElement that has a primitive data
          type.
        """
        dataTypeChildren = list(subElement)
        dataTypeText = subElement.text

        if dataTypeChildren:
            # A simple-typed element cannot contain child elements, and
            # an undeclared attribute must never stand in for its text
            # value.
            cls._report_error(
                f"the '{subElement.tag.split('}')[-1]}' element has a "
                "simple type but contains child elements",
                code="unexpected-element",
                element=cls.__name__,
            )
            return None

        # Empty simple content is the empty lexical form: valid for
        # string types and invalid for everything else (XSD has no
        # 'empty element means true' convention, though 0.1 built
        # True here, making <x/> silently read as the string 'True').
        dataTypeVal = dataTypeText if dataTypeText is not None else ""

        try:
            with qname_context(cls._qname_bindings(subElement)):
                dataTypeValInst = subElCls(dataTypeVal)
        except (TypeError, ValueError) as e:
            cls._report_error(
                f"the value of the '{subElement.tag.split('}')[-1]}' element "
                f"is not valid for its type: {e}",
                code=getattr(e, "code", "value"),
                element=cls.__name__,
                constraint=getattr(e, "constraint", None),
            )
            if _mode_for(cls).invalid_value == "raw":
                return cls._rawPrimitiveValue(subElement, dataTypeText)
            return None
        dataTypeValInst._attribs_ = dict(subElement.attrib)
        # Preserve the value as the datatype normalized it: a
        # whitespace-collapsing type yields the collapsed form, while an
        # ``xs:string`` (or ``xml:space="preserve"``) content keeps its
        # significant leading and trailing whitespace.  Do not use
        # ``str.strip()`` here -- it would discard the preserved spaces.
        dataTypeValInst._value_ = (
            [
                dataTypeValInst.lexical()
                if isinstance(dataTypeValInst, XsdDataType)
                else str(dataTypeValInst)
            ]
            if dataTypeText is not None
            else None
        )
        dataTypeValInst._children_ = dataTypeChildren

        return dataTypeValInst

    @classmethod
    def _rawPrimitiveValue(cls, subElement, dataTypeText):
        """Binds an invalid lexical value as an unvalidated string.

        Used by the ``raw`` invalid-value policy so a data-mapping user
        keeps the original text (and the report still records the
        problem). The stored value keeps the document's exact spelling
        rather than the stripped lexical form.
        """
        instance: Any = AnySimpleType(dataTypeText if dataTypeText is not None else "")
        instance._attribs_ = dict(subElement.attrib)
        instance._value_ = [dataTypeText] if dataTypeText is not None else None
        instance._children_ = []
        return instance

    @classmethod
    @source_scoped(1, "elementTag", bind_result=True)
    def makeGenericInstance(cls, elementTag, skipped=False):
        """Builds a pass-through instance for wildcard (``xs:any``)
        content.

        Undeclared children permitted by a wildcard are stored raw:
        attributes keep their lexical values, text is kept verbatim
        (generic content admits character data; see ``addValueTo``),
        and children are recursed generically. Called by
        ``addElementsTo()`` when the instance's type declares a
        wildcard.

        - ``elementTag`` - the undeclared xml element to store raw.
        - ``skipped`` - mark the subtree as bound by a
          ``processContents="skip"`` wildcard. The marker (checked by
          the identity-constraint walk) is only set when true, so
          ordinary generic instances are unchanged.
        """
        instance = SchemaBase()
        # Generic pass-through content admits character data, so its
        # text is bound verbatim rather than stripped and split.
        instance._elementOnly_ = False
        instance._name_ = cls._node_name(elementTag)
        instance._attribs_ = dict(elementTag.attrib)
        if skipped:
            instance._skipped_ = True
        cls.addValueTo(instance, elementTag)
        instance._children_ = []
        if occurrence_capture_active():
            capture_remaining_attributes(elementTag)
            capture_element_occurrence(
                elementTag,
                xsi_type_namespaces=_annotation_namespaces(cls, elementTag),
                actual_type=None,
                validation_attempted="none",
                bound=instance,
            )
        for child in elementTag:
            subInstance = cls.makeGenericInstance(child, skipped=skipped)
            cls._bindTail(subInstance, child)
            instance._children_.append(subInstance)
        return instance

    # ------------------------------------------------------------------
    # Descriptor access
    # ------------------------------------------------------------------

    def _getElements(self):
        """Returns the element descriptors visible to this instance.

        Walks the MRO of the instance's class collecting each class's
        own ``Element`` descriptors, least-derived first, so an
        extension's content model comes out in XSD order: base
        elements before extension elements. The merge keys on the
        declaration name, not the class-attribute key: a derived
        declaration replaces every inherited declaration of the same
        name (including an inherited declaration that a derived
        attribute forced onto an alias key), while several distinct
        declarations of one name inside one class body are all kept.

        The result depends only on the class, so it is cached weakly per
        class; the cached tuple is copied on return so a caller can
        mutate its list without corrupting later reads.
        """
        cls = type(self)
        cached = _GET_ELEMENTS_CACHE.get(cls)
        if cached is not None:
            return list(cached)
        ordered: dict[str, list] = {}
        for klass in reversed(cls.__mro__):
            own = [klass.__dict__[key] for key in klass.__dict__.get("_elementNames_", ())]
            if not own:
                continue
            ownNames = {descriptor.name for descriptor in own}
            for name in [name for name in ordered if name in ownNames]:
                del ordered[name]
            for descriptor in own:
                ordered.setdefault(descriptor.name, []).append(descriptor)
        result = [descriptor for entries in ordered.values() for descriptor in entries]
        _GET_ELEMENTS_CACHE[cls] = tuple(result)
        return result

    def descAttributes(self):
        """Returns a dictionary of the attribute descriptors.

        These attributes are from the schema and use descriptors, which
        are specified in the Attribute class in
        element_representatives, that help check element attribute
        values. Walks the MRO collecting each class's own attribute
        descriptors (derived classes shadow bases by name). Uses lazy
        evaluation by storing the descriptor attributes in a variable
        called ``_descAttrs_``, which it returns if this variable is
        set.
        """
        if "_descAttrs_" in self.__dict__:
            return self._descAttrs_
        attrs = {}
        for klass in type(self).__mro__:
            for name in klass.__dict__.get("_attributeNames_", ()):
                if name not in attrs:
                    attrs[name] = klass.__dict__[name]

        self.__dict__["_descAttrs_"] = attrs

        return attrs

    def descAttributeNames(self):
        """Returns a list that has all of the names of attribute
        descriptors. Calls ``descAttributes()``, and returns a list of
        the keys from that dictionary.
        """
        return list(self.descAttributes().keys())

    def _attributeWildcardAdmits(self, matchName) -> bool:
        """Whether the type's effective attribute wildcard admits *matchName*.

        A prohibited attribute use is not part of the type's
        {attribute uses}, so a wildcard that admits the attribute makes
        its presence valid and the prohibition is not enforced
        (attZ002).
        """
        cls = type(self)
        if not getattr(cls, "hasWildcardAttributes_", False):
            return False
        if getattr(_mode_for(cls), "namespaces", "legacy") != "strict":
            return False
        spec = getattr(cls, "effectiveAttributeWildcard_", None)
        if spec is None:
            return False
        parser = cls._parserHost()
        defined = _defined_declaration_names(parser, "attribute")
        return bool(
            spec.allows_name(matchName, getattr(cls, "_targetNamespace_", None), defined=defined)
        )

    def checkAttributes(self, usedAttrs, elementTag):
        """Checks to see that required attributes are used in the xml,
        and does other such checks on the attributes.

        Note: the attribute descriptors check the values in element
        attributes.

        - ``usedAttrs`` - a list containing the names of attributes
          that were put into the instance.

        - ``elementTag`` - the ElementTree tag for the instance that is
          being checked.
        """
        descriptorAttributes = self.descAttributes()

        descriptorAttributeNames = self.descAttributeNames()

        attrInElementTag = [xsi.xsi_attr_key(attr) for attr in elementTag.attrib]

        elementName = getattr(self, "_name_", None) or self.__class__.__name__

        if len(usedAttrs) > len(attrInElementTag):
            self._report_warning(
                "the parser recorded more attributes than the xml file contains",
                code="internal",
                element=elementName,
            )
        elif len(usedAttrs) < len(attrInElementTag):
            rejected = getattr(self, "_wildcardRejectedAttributes_", ())
            for attrET in attrInElementTag:
                if attrET in usedAttrs or attrET in rejected:
                    continue
                # The four built-in schema-instance attributes are allowed
                # to appear without a declaration (xsi:type, xsi:nil,
                # xsi:schemaLocation, xsi:noNamespaceSchemaLocation). Any
                # other attribute in the xsi namespace is an ordinary
                # attribute and must survive the declaration/wildcard
                # passes (attMd001-011). An XML-namespace attribute is
                # admitted only when the element's type actually allows it:
                # the implicit ``xml:*`` declarations are global components,
                # not automatic attribute uses, so a type with no attribute
                # wildcard (or explicit use) rejects ``xml:lang`` and friends
                # (open045). Everything else that survives the declaration
                # and wildcard passes is genuinely undeclared and makes the
                # instance invalid (AttrDecl ad_name00101m1-4,
                # ad_targetns00101m1-3).
                if xsi.is_builtin_xsi_attribute(attrET):
                    continue
                if namespace_of(attrET) == XML_NS and getattr(
                    self, "hasWildcardAttributes_", False
                ):
                    continue
                if attrET.startswith("xml:") or attrET.startswith("xmlns"):
                    continue
                self._report_error(
                    f"attribute '{attrET}' is not declared in the schema and was not parsed",
                    code="unexpected-attribute",
                    element=elementName,
                )
        for descriptorAttrName in descriptorAttributeNames:
            descriptor = descriptorAttributes[descriptorAttrName]
            matchName = self._instance_name_of(descriptor, is_attribute=True)
            # A declaration in the xsi namespace matches the instance
            # bookkeeping under its display spelling: the attribute pass
            # stored ``xsi:type``/``xsi:nil`` (Clark or raw spelling) under
            # those keys, so the required-use check must look the
            # declaration up the same way.
            if namespace_of(matchName) == xsi.XSI_NAMESPACE:
                lookupName = xsi.xsi_attr_key(matchName)
            else:
                lookupName = matchName
            found = lookupName in usedAttrs
            attrUse = descriptor.getUse()
            if attrUse == "required" and not found:
                self._report_error(
                    f"attribute '{descriptorAttrName}' is required but was not found",
                    code="missing-attribute",
                    element=elementName,
                    location=_source_location(elementTag, attribute=matchName),
                    location_precision="container",
                )
            if found and attrUse == "prohibited" and not self._attributeWildcardAdmits(matchName):
                self._report_error(
                    f"attribute '{descriptorAttrName}' is prohibited and "
                    "must not appear in the xml",
                    code="prohibited-attribute",
                    element=elementName,
                )
            attributeDescriptor = descriptor
            if found:
                self._checkFixedAttribute(attributeDescriptor, self, elementName, elementTag)
            elif namespace_of(matchName) == xsi.XSI_NAMESPACE:
                # The value constraint of a built-in xsi-namespace
                # declaration is never applied (XSD 1.1 §3.2.7): a
                # defaulted ``xsi:type`` must not dispatch, and a
                # defaulted ``xsi:nil`` must not nil the element.
                pass
            else:
                self._applyAttributeDefault(attributeDescriptor, self, elementName)

    def _checkFixedAttribute(
        self,
        attributeDescriptor: Any,
        instance: Any,
        elementName: str,
        elementTag: Any,
    ) -> None:
        """Validates a present attribute's value against ``fixed``.

        Both values are compared as typed values (through the
        attribute's type), so boolean spellings like 'true'/'1' agree.
        The fixed value is constructed under the instance element's
        QName bindings so a prefixed fixed value (``xsi:type``
        ``fixed="xs:integer"``) resolves like the stored value did.
        """
        fixed = attributeDescriptor.getFixed()
        if fixed is None:
            return None
        attributeType = attributeDescriptor.getType()
        if not issubclass(attributeType, XsdDataType):
            return None  # complex-typed attributes have no lexical fixed value
        stored = instance.__dict__.get(attributeDescriptor.name)
        try:
            with qname_context(self._qname_bindings(elementTag)):
                fixedInstance = attributeType(fixed)
        except Exception:
            self._report_error(
                f"fixed value {fixed!r} of attribute '{attributeDescriptor.name}' "
                "is not valid for its type",
                code="fixed-attribute",
                element=elementName,
            )
            return None
        if xsd_value_key(stored) != xsd_value_key(fixedInstance):
            self._report_error(
                f"attribute '{attributeDescriptor.name}' has a value that "
                f"conflicts with its fixed value {fixed!r}",
                code="fixed-attribute",
                element=elementName,
            )
        return None

    def _applyAttributeDefault(self, attributeDescriptor, instance, elementName):
        """Applies ``default``/``fixed`` values for an absent attribute.

        Per XSD 1.0, an absent attribute whose declaration carries a
        default (or a fixed value) takes that value. The value is
        applied through the attribute descriptor, so it is validated
        and stored typed; it is deliberately not added to the raw
        ``_attribs_`` container, keeping xml output faithful to the
        input document.
        """
        default = attributeDescriptor.getDefault()
        fixed = attributeDescriptor.getFixed()
        value = default if default is not None else fixed
        if value is None:
            return None
        # Bind through the declaration's own descriptor so an inherited
        # element sharing the name cannot capture the value.
        attributeDescriptor.__set__(instance, value)
        return None

    @staticmethod
    def dumpCls(cls):
        """For debugging purposes only. Logs the contents of a class at
        debug level.

        - ``cls`` - the class to dump the contents of.
        """
        logger.debug("In dumpCls[%s] bases = %s", cls.__name__, cls.__bases__)

        for key, value in cls.__dict__.items():
            logger.debug("  %s - %r", key, value)


from pyxsd.element_representatives.attribute import Attribute  # noqa: E402
from pyxsd.element_representatives.element import Element  # noqa: E402
from pyxsd.element_representatives.element_representative import (  # noqa: E402
    ElementRepresentative,
    componentKind,
)
