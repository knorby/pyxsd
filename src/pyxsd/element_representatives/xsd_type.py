import copy
import logging
import types
from collections.abc import Callable
from typing import Any

from pyxsd import facets
from pyxsd.binding import ParseModes
from pyxsd.content_model import compile_content_model
from pyxsd.element_representatives.element_representative import (
    ElementRepresentative,
    componentKind,
)
from pyxsd.exceptions import PyXSDError
from pyxsd.namespaces import local_name, local_part, namespace_of
from pyxsd.wildcards import (
    effective_attribute_wildcard,
    intersect_wildcard_specs,
    register_wildcard,
    union_wildcard_specs,
)
from pyxsd.xsd_data_types import NOTATION, AnySimpleType, XsdDataType, XsdList, qname_context

logger = logging.getLogger(__name__)

#: Marker stored in ``_generatedClass`` while a type's class is being
#: built. Re-entry into ``clsFor`` while the marker is present means the
#: type is part of a derivation cycle.
_CLASS_IN_PROGRESS = object()

#: Marks a simple-content restriction that applies its facets directly to
#: the complex type being built; ``clsFor`` replaces it with the new class
#: once that class exists.
_SELF_CONTENT = object()

#: The class attribute the compile stamps the owning ``Schema`` onto after a
#: generated class exists. This is the single source for the stamp spelling:
#: the compile (``pyxsd.schema``) and the lazy class builder both set this key.
OWNER_SCHEMA_ATTRIBUTE = "schema"

#: Class-attribute keys stamped on a generated class after the class body no
#: longer exists. An element or attribute declaration whose local name is one
#: of these is bound under its alias (see ``clsFor``), because the stamp would
#: otherwise replace the descriptor while ``_elementNames_``/
#: ``_attributeNames_`` still lists the key.
_STAMPED_CLASS_KEYS = frozenset({OWNER_SCHEMA_ATTRIBUTE})


def _extensionSelection(host):
    """Read the selection from a compile host or its owning compiled schema."""
    # Root type alternatives receive Schema itself; child alternatives and
    # eager class builders receive the compile host.
    return getattr(getattr(host, "_host", host), "extensions", None)


def _attribute_use_label(attr: Any, attrName: str | None) -> str:
    """The local name a duplicate-use diagnostic displays for *attr*.

    ``attrName`` is a bookkeeping key: a reference site's key is
    ``Type|attributeRef|ref``, so displaying it raw would leak the
    bookkeeping spelling into the message. The ref as written (its
    local part) reads like the declaration names beside it.
    """
    if getattr(attr, "isAttributeRef", False):
        ref = getattr(attr, "ref", None) or attrName
        return str(ref).split(":")[-1]
    return attrName or getattr(attr, "name", None) or "?"


def _isInlineTypeName(value: Any) -> bool:
    """Whether *value* is an unprefixed inline-type bookkeeping name.

    Such a name (``parent|tag``) is an identity in the component table,
    not a QName reference, so it must not be resolved through the
    schema's default namespace: SUN combined xsd011 binds the XML Schema
    namespace as its default ``xmlns``, which would otherwise corrupt the
    name. A prefixed pipe name (a redefine clone such as ``a:c|base``)
    still resolves through its prefix.
    """
    return isinstance(value, str) and "|" in value and ":" not in value.split("|", 1)[0]


class XsdType(ElementRepresentative):
    """Base class for SimpleType and ComplexType.

    In this class, the Python classes for all of the schema types are
    generated.
    """

    # Set by the Union ER for ``xs:union`` members; annotation only
    # (assigned dynamically, guarded with ``getattr`` at use sites).
    unionSpec: list[str]

    def __init__(self, xsdElement, parent):
        """The ``__init__`` for this class' subclasses.  Creates a blank
        list for enumerations.  Creates a blank dictionary for
        attributes.  Creates a blank list for attributeGroup reference
        sites.

        See ElementRepresentative for documentation.
        """
        self.enumerations = []
        self.attributes = {}
        self.attributeGroupRefs = []
        super().__init__(xsdElement, parent)

    def getContainingTypeName(self):
        """Since all types are containing types, this method returns its
        own name.
        """
        if self.name is None:
            self.name = self.getName()
        return self.name

    def getContainingType(self):
        """All types are containing types, so this works for all of the
        XSD types.
        """
        return self

    def getName(self):
        """Mostly normal ``getName()``, except it includes a means to make
        a type name if the type is the child of an element or some
        other tag. That name should look like this:

        ``elementName``|``type tag type``
        """
        name = ElementRepresentative.getName(self)
        if name is not None:
            return name
        # We are implicitly defined in an element
        element = self.parent
        name = f"{element.name}|{self.tagType}"
        # Sibling anonymous types under the same parent (for example
        # the inline simpleType members of a union) would otherwise
        # collide; only colliding candidates get a numeric suffix.
        from pyxsd.element_representatives.element_representative import (
            ComponentTable,
            registry,
        )

        table = getattr(self.getSchema(), "components", None)
        if not isinstance(table, ComponentTable):
            table = registry
        candidate = name
        counter = 0
        while candidate in table:
            counter += 1
            candidate = f"{name}|{counter}"
        name = candidate
        element.typeName = name
        return name

    def containsSchemaBase(self, bases):
        """Returns true if SchemaBase is in the bases list, false if it is
        not. Used by ``getBaseList()``.
        """
        return any(issubclass(base, SchemaBase) for base in bases)

    def getBaseList(self, host):
        """Creates a list for the base classes.

        Goes through the list of super classes to be added (all type
        classes), and adds them. Adds SchemaBase, if it is not already
        added.  Returns the list as a tuple, since the type factory
        must have the bases stored in a tuple, not a list.

        Honors ``final`` on the base type: if the base declares
        ``final="#all"`` (or the specific derivation method used
        here), the derivation is recorded as a validation error and
        the base is still used so parsing can continue.

        The compile host's extension selection (when one was
        given to ``Schema.compile``) contributes its mixins for this
        type ahead of the XSD base classes, so mixin members override
        the inherited classes' members while generated-class members
        win over every mixin; ``SchemaBase`` is still rooted last. A
        mixin the XSD base classes already carry is skipped — it is
        inherited through them.
        """
        baseList = []
        rawNames = list(self.superClassNames)
        if getattr(self, "listItemType", None) is not None and rawNames:
            # A simple type is either a list or derived from a base;
            # combining both would create classes with conflicting
            # instance layouts (str from the base, list from XsdList).
            self._report_ref_error(
                f"simpleType '{self.name}' cannot combine a list with a restriction or extension",
                code="conflicting-derivation",
            )
            rawNames = []
        for rawName in rawNames:
            if _isInlineTypeName(rawName):
                superClassName = rawName
            else:
                superClassName = self.resolveSchemaQName(rawName, parser=host)
            if superClassName in (self.name, self.expandedName):
                # A type deriving from itself would re-enter clsFor
                # forever; report the cycle and skip the base.
                self._report_ref_error(
                    f"type '{self.name}' derives from itself",
                    code="circular-derivation",
                )
                continue
            base = ElementRepresentative.typeFromName(superClassName, host, warn=False)
            if base is None:
                # An unresolved base must not reach issubclass() or
                # the ``types.new_class()`` factory: report it and keep
                # building so the rest of a large schema still loads.
                # ``warn=False`` above keeps the lookup from also
                # recording ``unknown-component`` for the same name.
                self._report_ref_error(
                    f"base type '{superClassName}' of '{self.name}' could not be resolved",
                    code="unknown-type",
                )
                continue
            self._checkFinal(base, superClassName)
            baseList.append(base)
        listItem = getattr(self, "listItemType", None)
        hasListDerivation = (
            listItem is not None or getattr(self, "listInlineItem", None) is not None
        )
        if hasListDerivation and not any(
            isinstance(base, type) and issubclass(base, XsdList) for base in baseList
        ):
            # A schema-declared xs:list simple type is a value list, not
            # a scalar derived from a base; the item declaration
            # converts each token (see XsdList and the class's itemType).
            baseList.append(XsdList)
        # Registry-selected mixins lead the base tuple: C3 merges the
        # first direct base's MRO earliest, so a mixin appended after
        # the XSD base classes would linearize behind their
        # ``SchemaBase`` and never override an inherited member. From
        # the leading position a mixin's members override everything
        # inherited (XSD base classes and their own mixins) while the
        # generated class's namespace still wins over every mixin, and
        # ``SchemaBase`` stays rooted last.
        #
        # A mixin the XSD base classes already carry — the registry
        # matched the base type too — is skipped: the base's MRO
        # requires the mixin to follow the base while a direct
        # leading entry would require the opposite, which no
        # linearization satisfies. Inherited through the base, the
        # mixin still overrides the base's own members and still
        # appears (once) in the derived class's MRO.
        mixinBases = self._mixinBases(host)
        if mixinBases:
            inherited = {id(klass) for base in baseList for klass in getattr(base, "__mro__", ())}
            mixinBases = [mixin for mixin in mixinBases if id(mixin) not in inherited]
            if mixinBases:
                baseList = [*mixinBases, *baseList]
        if not self.containsSchemaBase(baseList):
            baseList.append(SchemaBase)
        return tuple(baseList)

    def _mixinBases(self, host):
        """The registry-selected mixins for this type, precedence-ordered.

        The compile host carries the selection frozen by
        ``Schema.compile``; a host without one — a
        live parser resolving a lazily built class, say — selects
        nothing, keeping class generation unchanged.

        Returned as a tuple so :meth:`_primaryBase` can filter the
        mixin entries out of a base list by identity.
        """
        selection = _extensionSelection(host)
        if selection is None:
            return ()
        # The owning schema ER lets the selection resolve raw path
        # entries against the composed declaration tree (complete by
        # class-building time), once per compile.
        return selection.mixins_for(self, self.getSchema())

    def _primaryBase(self, host, bases):
        """The first non-mixin base of the class being built.

        :meth:`getBaseList` puts the registry-selected mixins ahead of
        the XSD base classes; the facet and simple-content machinery
        reads the XSD base specifically, so mixin entries are skipped
        here. Without mixins this is ``bases[0]``, exactly as before.
        """
        mixins = self._mixinBases(host)
        if not mixins:
            return bases[0] if bases else None
        mixin_ids = {id(mixin) for mixin in mixins}
        for base in bases:
            if id(base) not in mixin_ids:
                return base
        return None

    def _listItemClass(self, host):
        """Resolves the ``itemType`` of a schema-declared list simple type.

        Returns ``None`` when this type is not a list type. An
        unresolvable item type is reported and anySimpleType is used so
        the rest of the schema can still load.
        """
        rawName = getattr(self, "listItemType", None)
        if rawName is None:
            inline = getattr(self, "listInlineItem", None)
            if inline is None:
                return None
            # A list whose item type is an inline ``simpleType``: build
            # that declaration so its facets are enforced per token
            # (msData stH004, SUN ST_baseTD00301m).
            itemCls = inline.clsFor(host)
            return itemCls if itemCls is not None else AnySimpleType
        if _isInlineTypeName(rawName):
            itemName = rawName
        else:
            itemName = self.resolveSchemaQName(rawName, parser=host)
        itemCls = ElementRepresentative.typeFromName(itemName, host, warn=False)
        if itemCls is None:
            self._report_ref_error(
                f"item type '{itemName}' of list type '{self.name}' could not be resolved",
                code="unknown-type",
            )
            return AnySimpleType
        return itemCls

    def getDerivation(self) -> str | None:
        """Returns ``"extension"``, ``"restriction"`` or ``None``.

        The method is read from this type's own content: an
        ``Extension`` child (possibly below a ``ComplexContent``
        wrapper) means extension, a ``Restriction`` means restriction.
        """
        derivation = None
        for child in getattr(self, "processedChildren", []):
            childName = child.__class__.__name__ if child is not None else ""
            if childName == "Extension":
                derivation = "extension"
            elif childName == "Restriction":
                derivation = derivation or "restriction"
            elif childName in ("ComplexContent", "SimpleContent"):
                for grandchild in getattr(child, "processedChildren", []):
                    grandName = grandchild.__class__.__name__ if grandchild is not None else ""
                    if grandName == "Extension":
                        derivation = "extension"
                    elif grandName == "Restriction":
                        derivation = derivation or "restriction"
        return derivation

    def _reportMissingDerivationBase(self):
        """Reports restrictions and extensions that declare no base.

        A restriction may derive from an inline ``simpleType`` instead,
        so only extensions and restrictions without either are errors.
        The derivation ER itself cannot report during construction (the
        parser may not be attached yet), so the check runs while the
        containing type builds its class.
        """
        derivations = []
        for child in getattr(self, "processedChildren", None) or ():
            if child is None:
                continue
            childName = child.__class__.__name__
            if childName in ("Restriction", "Extension"):
                derivations.append(child)
            elif childName in ("ComplexContent", "SimpleContent"):
                for grandchild in getattr(child, "processedChildren", None) or ():
                    if grandchild is not None and grandchild.__class__.__name__ in (
                        "Restriction",
                        "Extension",
                    ):
                        derivations.append(grandchild)
        for derivation in derivations:
            if not getattr(derivation, "hasNoBase", False):
                continue
            if derivation.__class__.__name__ == "Restriction":
                message = (
                    f"restriction of type '{self.name}' has neither a base "
                    "attribute nor an inline simple type"
                )
            else:
                message = f"extension of type '{self.name}' has no base attribute"
            self._report_ref_error(message, code=f"{derivation.__class__.__name__.lower()}-base")

    def _checkFinal(self, base, superClassName):
        """Reports a ``final`` violation against a derivation base.

        ``final="#all"`` forbids any further derivation; the specific
        spellings (``extension``/``restriction``) forbid that method.
        The derivation method is detected from this type's own
        content: an ``Extension`` child means extension, a
        ``Restriction`` child means restriction.
        """
        if base is None:
            return
        if not issubclass(base, SchemaBase):
            # Built-in types cannot declare ``final``; only
            # user-defined types (which carry SchemaBase in their mro)
            # can.
            return
        # The base class's ``name`` attribute is unreliable (an element
        # named 'name' can replace the metadata string), so resolve the
        # base ER by the base reference's expanded name instead.
        if _isInlineTypeName(superClassName):
            # A bookkeeping name is an identity, not a QName reference
            # (see ``getBaseList``); it is looked up unchanged.
            lookupName = superClassName
            namespace = None
            lookupByNamespace = False
        else:
            resolved = self.resolveSchemaQName(superClassName)
            namespace = namespace_of(resolved)
            lookupName = local_name(resolved) if namespace is not None else local_part(resolved)
            lookupByNamespace = True
        parser = self._effectiveParser()
        strict = getattr(getattr(parser, "mode", None), "namespaces", "legacy") == "strict"
        if strict and lookupByNamespace:
            # The expanded name selects the declaration, so a
            # same-local-name type in another namespace cannot make the
            # lookup ambiguous and hide the base's ``final`` value. A
            # reference that resolves to no namespace selects exactly
            # the no-namespace declaration (``namespace=None``).
            baseER = self.getSchema().components.getFromName(
                lookupName, kind="type", namespace=namespace, warn=False
            )
        else:
            # A legacy compile reports composed components in the main
            # schema's namespace, so the historical ambiguity-tolerant
            # local-name lookup stays the fallback.
            baseER = ElementRepresentative.getFromName(lookupName, kind="type", warn=False)
        final = getattr(baseER, "final", None) if baseER is not None else None
        if final is None and baseER is not None:
            # A type that states no ``final`` takes the declaring schema
            # document's ``finalDefault`` (Saxon simple005).
            baseSchema = None
            getter = getattr(baseER, "getSchema", None)
            if getter is not None:
                baseSchema = getter()
            if baseSchema is not None:
                final = getattr(baseSchema, "tagAttributes", {}).get("finalDefault")
        if final is None:
            return
        derivation = self.getDerivation()
        finalTokens = str(final).split()
        violates = "#all" in finalTokens or (derivation is not None and derivation in finalTokens)
        if violates:
            message = (
                f"type '{self.name}' derives by {derivation or 'extension/restriction'} "
                f"from '{superClassName}', whose final value is '{final}'"
            )
            self._reportSchemaError(message, code="final")

    def getElements(self):
        """Returns a blank list.

        Subclasses use this function to return elements, but this
        function is called elsewhere on all of the types.
        """
        return []

    def resolveAttributeGroupRefs(self, host):
        """Merges referenced attributeGroups into this type's
        attributes.

        Each attributeGroup reference site recorded on this type is
        resolved against the schema's ``attributeGroups`` dictionary;
        the named group's attribute descriptors are added to this
        type's attribute dictionary (local declarations win over
        referenced ones on a name conflict). Unresolvable references
        are recorded on the validation report.
        """
        for refSite in self.attributeGroupRefs:
            groupName = refSite.ref.split(":")[-1]
            group = refSite._resolve_group(parser=host, for_class_building=True)
            if group is None:
                message = (
                    f"attributeGroup reference '{refSite.ref}' in type "
                    f"'{self.name}' could not be resolved"
                )
                self._report_ref_error(message, code="unknown-attributeGroup")
                continue
            groupKey = getattr(group, "expandedName", None) or groupName
            for spec in getattr(group, "wildcardElementSpecs", ()):
                register_wildcard(self, spec)
            for spec in getattr(group, "wildcardAttributeSpecs", ()):
                register_wildcard(self, spec)
            for attrName, attr in self._collectAttributeGroup(
                group, frozenset({groupKey}), host
            ).items():
                if attr.getUse() == "prohibited":
                    # A prohibited use contributed by an attributeGroup
                    # is not an attribute use of the referring type
                    # (attZ015); the base type's own use, if any, stays.
                    continue
                if self._attributeCollides(self.attributes.values(), attr, host):
                    # A complex type's {attribute uses} must not contain
                    # two uses with the same expanded name; a group
                    # contributing a name the type already has (from its
                    # own declaration or an earlier group) is a schema
                    # error, not a silent override (attQ009, attQ013).
                    self._report_ref_error(
                        f"attribute '{attrName}' is contributed more than "
                        f"once to type '{self.name}' (from attributeGroup "
                        f"'{groupName}')",
                        code="duplicate-attribute",
                    )
                    continue
                attr.host = host
                self.attributes[attrName] = attr
        self._applyDefaultAttributeGroup(host)

    def _applyDefaultAttributeGroup(self, host) -> None:
        """Merges the schema document's default attribute group into this type.

        XSD 1.1 §3.1.2: when a schema document carries ``defaultAttributes``
        and the type does not set ``defaultAttributesApply="false"`` (the
        parser records the resolved group on ``defaultAttributeGroup``), the
        group's attribute uses and attribute wildcard join the type's. An
        attribute name already contributed by the type's own declaration or
        by an explicitly referenced group is a duplicate attribute use
        (si02), reported rather than silently shadowed.

        Duplicates compare by expanded name (``_attributeCollides``),
        like the explicit attribute-group references: a use the group
        contributes by reference and a direct declaration of the same
        local name collide when their QNames name one expanded name,
        while a same-local-name pair of distinct namespaces (or forms)
        stays two distinct uses (attQ019) -- the bookkeeping keys alone
        say neither.
        """
        group = getattr(self, "defaultAttributeGroup", None)
        if group is None:
            return
        groupName = getattr(group, "name", None) or "?"
        groupKey = getattr(group, "expandedName", None) or groupName
        for spec in getattr(group, "wildcardElementSpecs", ()):
            register_wildcard(self, spec)
        for spec in getattr(group, "wildcardAttributeSpecs", ()):
            register_wildcard(self, spec)
        for attrName, attr in self._collectAttributeGroup(
            group, frozenset({groupKey}), host
        ).items():
            if self._attributeCollides(self.attributes.values(), attr, host):
                self._report_ref_error(
                    f"attribute '{_attribute_use_label(attr, attrName)}' is contributed "
                    f"both by the schema's default attribute group '{groupName}' "
                    f"and by type '{self.name}'",
                    code="duplicate-attribute",
                )
                continue
            attr.host = host
            self.attributes[attrName] = attr

    def _attributeMatchName(self, attr, host) -> str | None:
        """The expanded instance name an attribute use matches under.

        Two attribute uses collide only when their qualified names match;
        two declarations with one local name in different namespaces (or
        with different forms) are distinct (attQ019). The identity is
        namespace-aware in every mode: legacy instance matching discards
        namespaces, so comparing the declared expanded names is what
        keeps a resolved ``xml:lang`` reference from colliding with an
        unqualified same-local-name declaration. A reference site
        contributes the expanded name its own QName names, so an
        unresolved reference never collides with a local declaration of
        the same local name.
        """
        name = attr.expandedInstanceName(is_attribute=True, parser=host)
        return name if name is not None else getattr(attr, "name", None)

    def _attributeCollides(self, existing, candidate, host) -> bool:
        """Whether *candidate* reuses an expanded name already present."""
        key = self._attributeMatchName(candidate, host)
        if key is None:
            return False
        return any(self._attributeMatchName(attr, host) == key for attr in existing)

    def resolveAttributeRefs(self, host):
        """Resolves attribute reference sites to global declarations.

        A ``<xs:attribute ref="..."/>`` has no name or type of its own;
        the referenced global declaration supplies both. Resolved sites
        adopt the declaration's name so instance matching and Python
        access use the real attribute name. Unresolvable references are
        reported and dropped rather than crashing class construction.
        A resolved use whose expanded name is already present is a
        duplicate attribute use (attQ011, attQ012).
        """
        resolved = {}
        match_names: dict[str, object] = {}
        for attr in self.attributes.values():
            effective = self._resolveAttributeRef(attr, host)
            if effective is None:
                continue
            key = self._attributeMatchName(effective, host)
            if key is not None and key in match_names:
                self._report_ref_error(
                    f"attribute '{effective.name}' is contributed more than "
                    f"once to type '{self.name}'",
                    code="duplicate-attribute",
                )
                continue
            if key is not None:
                match_names[key] = effective
            localKey = effective.name
            if localKey in resolved:
                # Two uses share a local name but have distinct expanded
                # names (different namespaces): keep both, the later one
                # under its expanded name, so instance matching can
                # address each (attQ019).
                localKey = key if key is not None else localKey
                while localKey in resolved:
                    localKey = f"{localKey}|2"
            resolved[localKey] = effective
        self.attributes = resolved

    def _globalAttributeCandidates(self, host):
        """Returns the global attribute declarations a ref may resolve to.

        In ``strict`` namespace mode the per-type ``attributes`` mapping
        is keyed by local name, so two global attributes that share a
        local name but live in different namespaces (for example
        ``r:id`` and the injected ``xml:id``) collapse onto one key. The
        parser-owned component table preserves both by expanded name, so
        gather the global attribute declarations from it instead. In
        ``legacy`` mode the historical mapping loses the same
        declarations to its merge: a global that shares a local name
        with another document's (wml's ``r:id`` against the merged
        winner) is reachable only through the composed tree, so the
        candidates come from there.
        """
        schema = self.getSchema()
        mode = getattr(host, "mode", ParseModes.NAMESPACED)
        if getattr(mode, "namespaces", "strict") != "strict":
            candidates = []
            for child in getattr(schema, "processedChildren", None) or ():
                if (
                    child is not None
                    and componentKind(child) == "attribute"
                    and not getattr(child, "isAttributeRef", False)
                    # Only global declarations are valid ref targets; a
                    # local declaration that happens to share the name
                    # must not satisfy the reference.
                    and child.checkTopLevelType()
                ):
                    candidates.append(child)
            return candidates or schema.attributes.values()
        table = getattr(schema, "components", None)
        if not table:
            return schema.attributes.values()
        candidates = []
        for entries in table.values():
            for entry in entries:
                if (
                    componentKind(entry) == "attribute"
                    and not getattr(entry, "isAttributeRef", False)
                    # Only global declarations are valid ref targets; a
                    # local declaration that happens to share the name
                    # must not satisfy the reference.
                    and entry.checkTopLevelType()
                ):
                    candidates.append(entry)
        return candidates

    def _resolveAttributeRef(self, attr, host):
        """Returns the effective attribute for a reference site.

        Non-reference declarations are returned unchanged. A reference
        is resolved against the schema's global attributes; on success
        the site adopts the declaration's name and type, and on failure
        the problem is reported and ``None`` is returned.
        """
        if not getattr(attr, "isAttributeRef", False):
            return attr
        candidate = attr.resolveReference(
            attr.ref, self._globalAttributeCandidates(host), parser=host
        )
        if candidate is None:
            message = (
                f"attribute reference '{attr.ref}' in type '{self.name}' could not be resolved"
            )
            self._report_ref_error(message, code="unknown-attributeRef")
            return None
        attr.referredAttribute = candidate
        attr.name = candidate.name
        if "type" not in attr.__dict__:
            # An untyped global declaration (anySimpleType) has no
            # ``type`` entry; the reference site adopts it through
            # ``getType`` instead of copying an absent attribute.
            candidateType = getattr(candidate, "type", None)
            if candidateType is not None:
                attr.type = candidateType
        attr.host = host
        # The referred global declaration may not have been reached while
        # building its containing type's class, so it can lack the
        # parser binding that ``getType`` needs. Give it one.
        candidate.host = host
        return attr

    def _collectAttributeGroup(self, group, visited, host):
        """Returns a group's attributes including nested group refs.

        Direct declarations win over those pulled in from a nested
        ``attributeGroup`` reference. Circular references are skipped
        rather than recursed into: XSD 1.1 allows a circular attribute
        group definition (bug 15795), so the cycle is not an error.
        Every visited group's wildcards are registered on the referring
        type, so an ``xs:anyAttribute`` inside a group definition reaches
        the type's effective attribute wildcard.
        """
        for spec in getattr(group, "wildcardElementSpecs", ()):
            register_wildcard(self, spec)
        for spec in getattr(group, "wildcardAttributeSpecs", ()):
            register_wildcard(self, spec)
        collected = dict(group.attributes)
        for refSite in getattr(group, "attributeGroupRefs", []):
            nestedName = refSite.ref.split(":")[-1]
            nested = refSite._resolve_group(parser=host, for_class_building=True)
            if nested is None:
                message = (
                    f"attributeGroup reference '{refSite.ref}' in group "
                    f"'{group.name}' could not be resolved"
                )
                self._report_ref_error(message, code="unknown-attributeGroup")
                continue
            nestedKey = getattr(nested, "expandedName", None) or nestedName
            if nestedKey in visited:
                # A reference back into the current chain closes a cycle;
                # XSD 1.1 accepts it (bug 15795, attgC010/C020/C031/D015).
                continue
            for spec in getattr(nested, "wildcardElementSpecs", ()):
                register_wildcard(self, spec)
            for spec in getattr(nested, "wildcardAttributeSpecs", ()):
                register_wildcard(self, spec)
            for attrName, attr in self._collectAttributeGroup(
                nested, visited | {nestedKey}, host
            ).items():
                collected.setdefault(attrName, attr)
        return collected

    def _effectiveAttributeWildcard(self, bases):
        """Computes the type's effective attribute wildcard.

        The type's own wildcards — a local ``xs:anyAttribute`` plus the
        ones its attribute groups contribute — combine by intersection
        (errata E1-10). The result then combines with the first base
        class's effective wildcard: an extension unions the two, a
        restriction (or any other derivation) intersects them, and a
        single contribution stands alone. Returns ``None`` when no
        wildcard applies. A base class without the stamped effective
        wildcard falls back to its own stamped specs, so classes built
        before the stamp existed behave like their declarations.
        """
        ownSpecs = getattr(self, "wildcardAttributeSpecs", None)
        target = self.getNamespace()
        own = effective_attribute_wildcard(ownSpecs, target) if ownSpecs else None
        baseSpec = None
        for base in bases:
            if not isinstance(base, type):
                continue
            baseSpec = base.__dict__.get("effectiveAttributeWildcard_")
            if baseSpec is None:
                baseOwn = base.__dict__.get("wildcardAttributeSpecs_")
                if baseOwn:
                    baseSpec = effective_attribute_wildcard(
                        baseOwn, base.__dict__.get("_targetNamespace_")
                    )
            if baseSpec is not None:
                break
        if own is None:
            if self.getDerivation() == "restriction":
                # A restriction that states no wildcard drops the base's
                # (the intersection is empty): an attribute wildcard is
                # never inherited across a restriction (SUN test008,
                # XSD 1.1 §3.4.6.3).
                return None
            return baseSpec
        if baseSpec is None:
            return own
        if self.getDerivation() == "extension":
            return union_wildcard_specs(baseSpec, own, target)
        return intersect_wildcard_specs(baseSpec, own, target)

    def _report_ref_error(self, message, *, code):
        """Records a schema-reference problem on the parser's report.

        Falls back to logging when no parser is attached (for example
        when classes are built in isolation).
        """
        self._reportSchemaError(message, code=code)

    def _mergedLookup(self, name, host):
        """The class a (resolved) member name finds on the merged path."""
        if name in host.classes:
            return host.classes[name]
        return ElementRepresentative.typeFromName(name, host, warn=False)

    def _declaredMemberClass(self, reference, memberName, host):
        """The member class a ``memberTypes`` reference denotes.

        The reference is resolved against the schema document that
        wrote it first: when that document declares a type with the
        reference's local name, that declaration is the member — even
        where the legacy merged lookup would land on a same-local-name
        declaration from another composed document. DrawingML's
        ``ST_Percentage`` union takes the shared-types string
        restriction as its second member this way, rather than
        resolving to itself and shedding the member.

        References that name no namespace, or whose document declares
        no such type (a built-in, or a namespace no schema supplied),
        keep the merged lookup.
        """
        declared = self.referenceTargetDeclaration(reference)
        if declared is not None:
            member = declared.clsFor(host)
            if member is not None:
                return member
        return self._mergedLookup(memberName, host)

    def makeUnionClass(self, host):
        """Produces the class for a union simple type.

        Member classes are resolved in order: named members first
        (``memberTypes``), then inline ``simpleType`` children; members
        that are themselves unions are flattened. The resulting class
        validates a value by trying each member type in order; a value
        that matches no member raises ``TypeError``.

        Validated instances are union-class instances wrapping the
        first successfully validated member value in ``memberValue``,
        so ``isinstance`` checks against the union class succeed and
        ``str``/``repr``/``==``/``hash`` delegate to the wrapped value.

        Registry-selected mixins fold into the union class the same way
        :meth:`getBaseList` folds them into a restriction or list
        class: leading the base tuple, ahead of ``XsdDataType``, so a
        mixin's methods are callable on bound values and its
        ``__pyxsd_validate__`` hook fires on the union-validated
        instance.

        Note: members are validated through ``__new__`` (skipping
        ``__init__``), because schema-derived member classes also
        inherit ``SchemaBase.__init__``, which takes no value.
        """
        members = []
        for reference in self.unionSpec:
            memberName = reference
            if _isInlineTypeName(reference):
                # An inline-type bookkeeping name is not a reference.
                resolved = self._mergedLookup(reference, host)
            else:
                memberName = self.resolveSchemaQName(reference, parser=host)
                resolved = self._declaredMemberClass(reference, memberName, host)
            if resolved is None:
                # A ``memberTypes`` name that resolves to no type is a
                # schema error; report it rather than silently
                # accepting a union over an undefined type. The
                # ``warn=False`` lookup above leaves the reporting to
                # this site alone (report hygiene: no stray
                # ``unknown-component`` alongside).
                self._report_ref_error(
                    f"member type '{memberName}' of union '{self.name}' could not be resolved",
                    code="unknown-type",
                )
                continue
            if vars(resolved).get("_unionMembers"):
                # A member that is *itself* a union (declares its own
                # members) flattens. A restriction of a union inherits
                # ``_unionMembers`` through its MRO but is a distinct
                # declaration; flattening it would expose the base
                # union's members as if they were members here, which the
                # corpus rejects (simple015).
                members.extend(resolved._unionMembers)
            else:
                members.append(resolved)

        # Inline ``simpleType`` members are built from their own ER
        # directly.  Name lookup would miss them because an anonymous
        # member is not in the component table under the pipe name the
        # union records (D3_4_28v04, D3_4_26v03, D3_4_27v03).
        for inlineER in getattr(self, "unionInline", ()):
            resolved = inlineER.clsFor(host)
            if resolved is None:
                logger.warning(
                    "inline union member %r of %r could not be built and was skipped",
                    getattr(inlineER, "name", inlineER),
                    self.name,
                )
                self._reportSchemaWarning(
                    f"inline union member {getattr(inlineER, 'name', inlineER)!r} of "
                    f"{self.name!r} could not be built and was skipped",
                    code="union-member-skipped",
                    phase="schema",
                )
                continue
            if vars(resolved).get("_unionMembers"):
                members.extend(resolved._unionMembers)
            else:
                members.append(resolved)

        def __new__(cls, value):
            for member in members:
                try:
                    validated = member.__new__(member, value)
                except (TypeError, ValueError):
                    continue
                instance = object.__new__(cls)
                instance.memberValue = validated
                return instance
            raise TypeError(f"invalid {self.name} value: {value!r} matches no member type")

        def __repr__(self):
            return repr(self.memberValue)

        def __str__(self):
            return str(self.memberValue)

        def __eq__(self, other):
            if other.__class__ is type(self):
                return self.memberValue == other.memberValue
            return self.memberValue == other

        def __hash__(self):
            return hash(self.memberValue)

        # Mixins lead the base tuple (same placement as in
        # ``getBaseList``): C3 puts them in front of ``XsdDataType``,
        # whose members are class-level helpers only, so mixin members
        # and the hook win while the union namespace (``__new__`` and
        # friends) still overrides everything inherited.
        mixinBases = self._mixinBases(host)
        union = self._newClass(
            host,
            (*mixinBases, XsdDataType),
            lambda ns: ns.update(
                {
                    "__new__": __new__,
                    "__repr__": __repr__,
                    "__str__": __str__,
                    "__eq__": __eq__,
                    "__hash__": __hash__,
                    "_unionMembers": members,
                    "name": self.name,
                    "__doc__": self.__doc__,
                }
            ),
        )
        return union

    def _facetNamespace(self, host, bases):
        """Builds the facet-enforcement entries for a simple type's class.

        Only ``SimpleType`` classes carry facets here; a complex type
        with ``simpleContent`` applies its facets through
        :meth:`_simpleContentNamespace`.
        """
        if self.__class__.__name__ != "SimpleType":
            return {}
        base = self._primaryBase(host, bases)
        parent = getattr(base, "_facetConstraints_", None) if isinstance(base, type) else None
        return self._constraintNamespace(host, self, base, parent)

    def _checkNotationRestriction(self, base):
        """Reports XSD 1.1 NOTATION restriction violations.

        A *direct* restriction of ``xs:NOTATION`` must carry an
        enumeration facet (Schema Component Constraint), and every
        enumeration value must name a notation declared in the schema
        (simple094, simple095). A type derived from such a restriction
        may add other facets without repeating the enumeration, so only
        the primitive itself is checked.
        """
        if base is not NOTATION:
            return
        # ``self.enumerations`` and ``_notationEnumerations`` describe
        # the same facets: every ``Enumeration`` ER appends its value to
        # the containing type's list, and enumeration facets sit
        # directly under this type's restriction (two levels of
        # ``processedChildren``). The emptiness guard below and the walk
        # that follows must therefore stay in step.
        enumerations = list(getattr(self, "enumerations", None) or ())
        if not enumerations:
            self._report_ref_error(
                "a restriction of NOTATION must include an enumeration facet",
                code="notation-enumeration-required",
            )
            return
        declared = self._declaredNotations()
        for enumeration in self._notationEnumerations():
            value = enumeration.value
            # NOTATION values use QName lexical mapping at their own element.
            # Appendix F.1 does not rewrite enumeration/@value, so an unprefixed
            # value with no default namespace remains no-namespace even when the
            # notation declaration is chameleon-adopted.
            resolved = enumeration.resolveSchemaQName(value) if value else ""
            namespace = namespace_of(resolved)
            if namespace is None:
                namespace = enumeration.referenceNamespace(value)
            if (namespace, local_part(resolved)) not in declared:
                self._report_ref_error(
                    f"enumeration value '{value}' of a NOTATION restriction "
                    "is not a declared notation",
                    code="unknown-notation",
                )

    def _notationEnumerations(self) -> list:
        """The enumeration representatives under this type's restriction."""
        found = []
        for child in getattr(self, "processedChildren", None) or ():
            for grandchild in getattr(child, "processedChildren", None) or ():
                if type(grandchild).__name__ == "Enumeration":
                    found.append(grandchild)
        return found

    def _declaredNotations(self):
        """Returns the expanded names of the schema's notations."""
        table = getattr(self.getSchema(), "components", None)
        names: set[tuple[str | None, str]] = set()
        if table is None:
            return names
        for entries in table.values():
            for entry in entries:
                if type(entry).__name__ == "Notation" and entry.name:
                    names.add((entry.authoredNamespace(), str(entry.name)))
        return names

    def _constraintNamespace(self, host, source, base, parent):
        """Builds the ``_facetConstraints_``/``_assertionFacets_`` and
        ``__new__`` entries for a definition that restricts *base*.

        The constraint set is merged with the base class's own constraints
        (a restriction can only tighten), and the ``__new__`` wrapper
        applies the whiteSpace facet to the lexical form, constructs the
        value through the base class's validating ``__new__``, then checks
        every other facet and finally the XSD 1.1 ``xs:assertion`` facets
        (assertions accumulate across restriction steps).  A facet
        violation raises ``TypeError``, which the binding paths already
        record as a ``value`` issue; a failed assertion raises a coded
        ``SimpleAssertionError`` the binding paths record as
        ``assert-failed``.
        """
        from pyxsd.assertions import check_simple_assertions, compile_simple_assertions

        if getattr(getattr(host, "mode", None), "facets", "strict") == "off":
            return {}
        if not isinstance(base, type) or not issubclass(base, XsdDataType):
            return {}
        # Facet literals that are QNames (an enumeration value, a bound
        # on a QName-derived type) resolve against the schema document's
        # own prefix bindings, not the instance's.
        bindings = None
        namespace_context = getattr(host, "namespaceContext", None)
        if namespace_context is not None:
            try:
                bindings = namespace_context.bindings_for(self.xsdElement)
            except Exception:  # pragma: no cover - defensive
                bindings = None
        with qname_context(bindings):
            # A detached host (an ER built in isolation by a unit test) has
            # no processor version; it keeps the XSD 1.1 default.
            processor_version = getattr(host, "processor_version", facets.PATTERN_XSD_VERSION)
            result = facets.build_constraints(
                source,
                base,
                parent,
                base_factory=base,
                xsd_version=str(processor_version),
            )
        for message in result.errors:
            self._report_ref_error(message, code="facet")
        for message in result.conflicts:
            self._report_ref_error(message, code="facet-conflict")
        constraints = result.constraints
        # This type's own assertions; the base class's effective assertions
        # are injected by its own ``__new__`` (which this wrapper chains
        # through ``baseNew``), so the restriction step's set accumulates
        # without evaluating an inherited assertion twice (XSD 1.1 §4.3.15).
        assertion_facets = tuple(compile_simple_assertions(source))
        if constraints.is_empty and not assertion_facets:
            return {}
        baseNew: Any = base.__new__
        # Element classes whose type is (or extends) this simple type are
        # built bare by ``SchemaBase.makeInstanceFromTag`` and receive
        # their value later, so mirror the built-in behaviour for a
        # missing lexical value instead of requiring one.
        missing = object()

        def __new__(cls, value=missing, *args, **kwargs):
            if value is missing:
                return baseNew(cls, *args, **kwargs)
            lexical = value
            if constraints.white_space is not None and isinstance(lexical, str):
                lexical = facets.whitespace_transform(constraints.white_space, lexical)
            instance = baseNew(cls, lexical, *args, **kwargs)
            checked_lexical = lexical if isinstance(lexical, str) else None
            if not constraints.is_empty:
                constraints.check(instance, checked_lexical)
            check_simple_assertions(instance, checked_lexical, assertion_facets)
            return instance

        namespace: dict[str, Any] = {"__new__": __new__}
        if not constraints.is_empty:
            namespace["_facetConstraints_"] = constraints
        if assertion_facets:
            namespace["_assertionFacets_"] = list(assertion_facets)
        return namespace

    def _simpleContentNamespace(self, host, bases):
        """Builds the ``_simpleContentType_`` entry for a complex type.

        A complex type with ``simpleContent`` ultimately constrains a
        simple type.  An extension inherits its base's content type; a
        restriction either declares an inline simple type (which carries
        the facet machinery itself) or applies facets directly to the
        complex type.  The recorded class validates the element's lexical
        text when the instance binder constructs the value.
        """
        if self.__class__.__name__ != "ComplexType":
            return {}
        simple_content = self._firstProcessedChild(self, "SimpleContent")
        if simple_content is None:
            return {}
        derivation = None
        for name in ("Extension", "Restriction"):
            derivation = self._firstProcessedChild(simple_content, name)
            if derivation is not None:
                break
        if derivation is None:
            return {}
        base = self._primaryBase(host, bases)
        if derivation.__class__.__name__ == "Restriction":
            inline = self._firstProcessedChild(derivation, "SimpleType")
            if inline is not None:
                content_cls = inline.clsFor(host)
                if content_cls is None:
                    return {}
                return {"_simpleContentType_": content_cls}
            # A restriction of a complex simple-content type restricts
            # that type's content type, not the generated complex class
            # itself (whose name says nothing about the value space).
            facet_base = getattr(base, "_simpleContentType_", None)
            if not (isinstance(facet_base, type) and issubclass(facet_base, XsdDataType)):
                facet_base = base
            parent = (
                getattr(facet_base, "_facetConstraints_", None)
                if isinstance(facet_base, type)
                else None
            )
            namespace = self._constraintNamespace(host, self, facet_base, parent)
            namespace["_simpleContentType_"] = _SELF_CONTENT
            return namespace
        # Extension: the content type is the base type itself when the
        # base is a simple type, or the content type already carried by
        # the base complex type.
        content_cls = getattr(base, "_simpleContentType_", None)
        if content_cls is None and isinstance(base, type) and issubclass(base, XsdDataType):
            content_cls = base
        if content_cls is None:
            return {}
        return {"_simpleContentType_": content_cls}

    @staticmethod
    def _firstProcessedChild(parent, name):
        """The first processed child of *parent* whose ER class is *name*."""
        for child in getattr(parent, "processedChildren", None) or ():
            if child is not None and child.__class__.__name__ == name:
                return child
        return None

    def clsFor(self, host):
        """Produces a class for a schema type.

        This function only makes classes for tag types that are
        subclasses of XsdType. The class is created with
        ``types.new_class``, which resolves the correct metaclass and
        prepares the namespace properly. The lifecycle wiring happens
        automatically as the class is built: ``__set_name__`` binds
        each element and attribute descriptor to the new class, and
        ``SchemaBase.__init_subclass__`` records the descriptor
        bookkeeping (``_elementNames_``/``_attributeNames_``) without
        any manual registration here.

        Union simple types take a different route: ``makeUnionClass``
        builds a validating class that tries each member type in
        order. The registry-selected mixins fold into that class too,
        so a union simple type carries its mixins like every other
        declaration.

        AttributeGroup reference sites are resolved (and their
        descriptors merged) before the namespace is assembled.
        Wildcards on the type are recorded as class flags so the
        instance machinery can open pass-through slots.

        Calls ``getBaseList()`` to generate the tuple of bases;
        SchemaBase is in every base list, which is what runs the
        ``__init_subclass__`` hook. Adds the name and the doc string to
        the namespace. Stamps the parser-like host onto the attribute
        and element descriptors (their ``host`` attribute), so schema-
        time reference resolution works before the owning schema is
        stamped onto the class.
        """
        # One generated class per type ER: a base resolved through
        # ``typeFromName`` during another type's build is the same
        # object as the one stored in ``host.classes``, so
        # ``issubclass`` and MRO checks for derivation are reliable even
        # when a derived type is declared before its base.
        cached = getattr(self, "_generatedClass", None)
        if cached is not None:
            if cached is _CLASS_IN_PROGRESS:
                failure = getattr(self, "_extensionClassError", None)
                if failure is not None:
                    self._report_ref_error(failure, code="extension-class")
                    raise PyXSDError(failure)
                # Re-entry means an indirect derivation cycle (A derives
                # from B which derives from A): report it and let the
                # caller treat this base as unresolvable.
                self._report_ref_error(
                    f"type '{self.name}' is part of a circular derivation",
                    code="circular-derivation",
                )
                return None
            return cached
        self._generatedClass = _CLASS_IN_PROGRESS

        if getattr(self, "unionSpec", None) is not None:
            union = self.makeUnionClass(host)
            self._generatedClass = union
            self._stampOwnerSchema(union)
            return union

        self.resolveAttributeGroupRefs(host)
        self.resolveAttributeRefs(host)
        self._reportMissingDerivationBase()

        bases = self.getBaseList(host)
        if self.__class__.__name__ == "SimpleType":
            self._checkNotationRestriction(self._primaryBase(host, bases))
        namespace = {
            "name": self.name,
            "__doc__": self.__doc__,
            # Binding policy stamped at class-build time; the binding
            # sites in SchemaBase read it to decide what to do with
            # invalid or unresolved content.
            "_parseMode_": getattr(host, "mode", ParseModes.NAMESPACED),
        }
        # XSD 1.1 assertion set owned by this declaration; the bind-time hook
        # unions it with the base classes' sets by walking the MRO. The
        # class builder may run before the declaration sweep reaches this
        # declaration (a derived one resolves its base), so compile on demand.
        if self.__class__.__name__ == "ComplexType":
            from pyxsd.assertions import compile_assertions

            own_assertions: Any = compile_assertions(self)
        else:
            own_assertions = getattr(self, "compiledAssertions", None) or ()
        namespace["_assertions_"] = list(own_assertions)
        itemCls = self._listItemClass(host)
        if itemCls is not None:
            namespace["itemType"] = itemCls
        namespace.update(self._facetNamespace(host, bases))
        namespace.update(self._simpleContentNamespace(host, bases))
        # Expand group references before reading the wildcard metadata:
        # a wildcard contributed by a named group registers on this type
        # during expansion, and the class must stamp it so binding and
        # occurrence checks see it.
        elements = list(self.getElements())
        if getattr(self, "hasWildcardElements", False):
            namespace["hasWildcardElements_"] = True
        # The effective attribute wildcard folds in the wildcards the
        # attribute groups contribute and combines with the base class's
        # (extension unions, restriction intersects). A type without a
        # wildcard of its own still inherits its base's.
        effectiveWildcard = self._effectiveAttributeWildcard(bases)
        # Stamp the effective wildcard even when it is absent: a
        # restriction that drops the base's wildcard must not inherit it
        # through the Python MRO (SUN test008, XSD 1.1 §3.4.6.3).
        namespace["effectiveAttributeWildcard_"] = effectiveWildcard
        namespace["hasWildcardAttributes_"] = bool(
            getattr(self, "hasWildcardAttributes", False) or effectiveWildcard is not None
        )
        elementSpecs = getattr(self, "wildcardElementSpecs", None)
        if elementSpecs:
            namespace["wildcardElementSpecs_"] = list(elementSpecs)
        attributeSpecs = getattr(self, "wildcardAttributeSpecs", None)
        if attributeSpecs:
            namespace["wildcardAttributeSpecs_"] = list(attributeSpecs)
        namespace["_targetNamespace_"] = self.getNamespace()
        if self.tagAttributes.get("abstract") == "true":
            namespace["abstract_"] = True
        # Record the XSD content category explicitly. Generated simple
        # declarations inherit both a primitive Python class and
        # SchemaBase (for bookkeeping), so Python inheritance cannot
        # tell a simple declaration from a complex one at
        # instance-dispatch time.
        namespace["_contentKind_"] = (
            "simple" if self.__class__.__name__ == "SimpleType" else "complex"
        )
        # Element-only content model: instance validation rejects
        # character data unless the type is mixed or has simple content
        # (whose text is the value).
        mixed_method = getattr(self, "effectiveMixed", None)
        is_mixed = bool(mixed_method()) if mixed_method is not None else False
        has_simple_content = (
            self.__class__.__name__ == "ComplexType"
            and self._firstProcessedChild(self, "SimpleContent") is not None
        )
        namespace["_elementOnly_"] = not is_mixed and not has_simple_content
        # Derivation method and block are needed to validate xsi:type
        # overrides at instance time.
        namespace["_derivation_"] = self.getDerivation()
        blockValue = self.tagAttributes.get("block")
        if blockValue is None:
            blockValue = self.getSchemaBlockDefault()
        if blockValue:
            namespace["_block_"] = blockValue
        # Compile the particle tree before getElements() flattens and
        # folds group-reference occurrences onto the shared descriptors.
        contentModel = compile_content_model(self, host)
        if contentModel is not None:
            namespace["_contentModel_"] = contentModel
        # The instance matcher additionally admits the type's effective
        # open content (XSD 1.1 §3.4.4.3): a suffix wildcard after the
        # declared particles or an interleaved one around them. The
        # declared particle tree above stays open-content-free for the
        # schema-phase particle/UPA checks and for base composition.
        if self.__class__.__name__ == "ComplexType":
            effective = getattr(self, "effectiveOpenContent", lambda: None)()
            if effective is not None:
                from pyxsd.content_model import merge_open_content

                instanceModel = merge_open_content(contentModel, effective, host)
                if instanceModel is not None:
                    namespace["_instanceContentModel_"] = instanceModel

        # Accessor allocation must consider every inherited and
        # same-class declaration, not just the names assembled so far:
        # an alias that reuses an inherited key would shadow that
        # declaration out of the effective content model, and an alias
        # that collides with a later attribute would be overwritten by
        # it. Collect the occupied keys and declaration names first.
        inheritedKeys: set[str] = set()
        inheritedAttributeNames: set[str] = set()
        for base in bases:
            for klass in getattr(base, "__mro__", ()):
                for key in klass.__dict__.get("_elementNames_", ()):
                    inheritedKeys.add(key)
                for key in klass.__dict__.get("_attributeNames_", ()):
                    inheritedKeys.add(key)
                    inheritedAttributeNames.add(klass.__dict__[key].name)

        attributes = list(self.attributes.values())
        ownElementNames = {element.name for element in elements}
        ownAttributeNames = {attr.name for attr in attributes}

        def allocateAliasKey(base: str) -> str:
            """Returns *base* or the first free ``<base>_<n>`` key."""
            key = base
            suffix = 2
            while (
                key in namespace
                or key in ownElementNames
                or key in ownAttributeNames
                or key in inheritedKeys
            ):
                key = f"{base}_{suffix}"
                suffix += 1
            return key

        def allocateAlias(name: str) -> str:
            """Returns a free ``<name>_element`` class-attribute key."""
            return allocateAliasKey(f"{name}_element")

        def allocateAttributeAlias(name: str) -> str:
            """Returns a free ``<name>_attribute`` class-attribute key.

            Mirrors :func:`allocateAlias`: the natural accessor stays with
            the stamp (or an inherited declaration), so an attribute
            declaration bound under a stamped key moves aside instead of
            being overwritten after class creation.
            """
            return allocateAliasKey(f"{name}_attribute")

        for element in elements:
            element.host = host
            existing = namespace.get(element.name)
            if existing is not None and not isinstance(existing, str):
                # A repeated declaration or reference to the same
                # element name: keep both descriptors, disambiguating
                # only the class-attribute key (instance access and
                # xml matching keep using the element's real name).
                counter = 2
                key = f"{element.name}|{counter}"
                while key in namespace:
                    counter += 1
                    key = f"{element.name}|{counter}"
                namespace[key] = element
            elif (
                element.name in ownAttributeNames
                or element.name in inheritedAttributeNames
                or element.name in _STAMPED_CLASS_KEYS
            ):
                # An element and an attribute share a name (legal in
                # XSD), or the element's name is a class key the compile
                # stamps after creation (``schema``). The attribute or the
                # stamp keeps the natural accessor; the element is re-keyed
                # under ``<name>_element`` (with a numeric suffix when that
                # is taken). Marking the descriptor aliased before class
                # creation makes both its storage and its binding use the
                # alias, so no declaration is silently replaced.
                alias = allocateAlias(element.name)
                namespace[alias] = element
                element._aliased_ = True
            else:
                # The plain-string case is the historical quirk where
                # an element named 'name' replaces the name metadata.
                # An unnamed declaration (already reported as
                # ``declaration-name``) cannot be reached by name;
                # give it a synthetic key so the class ``__dict__``
                # keeps only string keys (Python 3.15 warns about
                # non-string keys).
                key = element.name if isinstance(element.name, str) else "_unnamed_element"
                if not isinstance(element.name, str):
                    counter = 2
                    while key in namespace:
                        key = f"_unnamed_element_{counter}"
                        counter += 1
                    # The synthetic key is an intentional binding (the
                    # declaration is already in error); mark it so the
                    # descriptor logs at debug instead of warning.
                    element._aliased_ = True
                namespace[key] = element

        # An inherited element shadowed by a derived attribute needs a
        # per-derived-class alias: the base descriptor cannot be
        # re-keyed without changing base instances, so the derived
        # class binds an aliased copy and the merge keeps it in place
        # of the inherited declaration.
        for attr in attributes:
            if attr.name in namespace:
                continue
            inherited = XsdType._findInheritedElement(bases, attr.name)
            if inherited is None:
                continue
            alias = allocateAlias(attr.name)
            copied = copy.copy(inherited)
            copied._aliased_ = True
            namespace[alias] = copied

        for attr in attributes:
            attr.host = host
            key = attr.name
            if not isinstance(key, str):
                # An unnamed attribute use (already reported as
                # ``declaration-name``) cannot be reached by name; a
                # synthetic key keeps the class ``__dict__`` string-only.
                key = "_unnamed_attribute"
                counter = 2
                while key in namespace:
                    key = f"_unnamed_attribute_{counter}"
                    counter += 1
                # Intentional binding (see the unnamed-element branch).
                attr._aliased_ = True
            elif key in _STAMPED_CLASS_KEYS:
                # The compile stamps the owning ``Schema`` onto the class
                # under this key after class creation (``cls.schema``);
                # binding the descriptor there would be replaced by the
                # stamp while ``_attributeNames_`` still lists the key.
                # Move the declaration to ``<name>_attribute`` so both the
                # stamp and the use survive.
                key = allocateAttributeAlias(key)
                attr._aliased_ = True
            if key in namespace:
                # Two attribute uses share a local name but differ in
                # namespace (attQ019): bind the later one under a unique
                # key so both descriptors reach ``_attributeNames_`` and
                # instance matching sees both expanded names.
                counter = 2
                key = f"{attr.name}|{counter}"
                while key in namespace:
                    counter += 1
                    key = f"{attr.name}|{counter}"
                attr._aliased_ = True
            namespace[key] = attr

        try:
            cls = self._newClass(host, bases, lambda ns: ns.update(namespace))
        except Exception:
            logger.exception(
                "class creation failed for %s (superClassNames=%r, bases=%r)",
                self.name,
                self.superClassNames,
                bases,
            )
            raise

        self._generatedClass = cls
        self._stampOwnerSchema(cls)
        if cls.__dict__.get("_simpleContentType_") is _SELF_CONTENT:
            # A direct-facet restriction is its own content type.
            cls._simpleContentType_ = cls  # type: ignore[attr-defined]
        return cls

    def _newClass(
        self, host: Any, bases: tuple[type, ...], populate: Callable[[dict[str, Any]], None]
    ) -> type:
        """Construct a class, adding selector context for mixin base conflicts."""
        selection = _extensionSelection(host)
        try:
            cls = types.new_class(self.name, bases, {}, populate)
        except TypeError as exc:
            if selection is not None and (message := selection.class_error(self, bases, exc)):
                # The immutable selection cannot recover on another parse.
                # Record the failure for alternatives, which may catch the
                # exception and fall back to the declared type.
                self._extensionClassError = message
                self._report_ref_error(message, code="extension-class")
                raise PyXSDError(message) from exc
            raise
        if selection is not None:
            selection.class_created(self, cls)
        return cls

    def _stampOwnerSchema(self, cls) -> None:
        """Stamps the owning compiled schema onto a lazily built class.

        Classes built during the compile are stamped in one pass at the
        end of it (the Schema object does not exist while a class is
        being built); a class built afterwards — an ``xs:alternative``'s
        inline type selected at binding time, say — is stamped here from
        the schema representative's back-reference, so the owner-schema
        stamp (the class's only parser seam) resolves for it too.
        """
        try:
            owner = getattr(self.getSchema(), "compiledSchema", None)
        except (AttributeError, RuntimeError):
            return
        if owner is not None:
            setattr(cls, OWNER_SCHEMA_ATTRIBUTE, owner)

    @staticmethod
    def _findInheritedElement(bases, name):
        """Returns the most-derived inherited element declaration.

        Walks each base's MRO (most-derived first) and returns the first
        element descriptor whose declaration name is ``name``, or
        ``None`` when no base declares it.
        """
        for base in bases:
            for klass in getattr(base, "__mro__", ()):
                for key in klass.__dict__.get("_elementNames_", ()):
                    descriptor = klass.__dict__[key]
                    if descriptor.name == name:
                        return descriptor
        return None


from pyxsd.schema_base import SchemaBase  # noqa: E402
