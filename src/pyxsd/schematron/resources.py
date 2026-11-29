"""Authorized Schematron source loading and the initial source model.

A load admits exactly one source.  A supplied
:class:`~pyxsd.resource_policy.ResourcePolicy` owns the read and a validating
parse; without one, a local path or caller-supplied stream is read directly and
:class:`~pyxsd.xml_policy.XmlParserPolicy` and
:class:`~pyxsd.xml_policy.XmlLimits` govern parsing, of the source and of every
include and external extends it names.  The admitted bytes feed
one :class:`~pyxsd.source_spans.SourceIndex` and one XDM document, so
well-formedness, structural budgets, and the source model all describe the same
revision.

Only a ``schema`` or ``library`` root in the ISO Schematron namespace is
accepted by this loader.  A ``library`` is admitted as a source for later
inclusion, not as a standalone validation schema; compilation rejects it
explicitly with that distinction.  A malformed or unsupported source raises
:class:`~pyxsd.schematron.errors.SchematronCompileError`, never an instance
verdict.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import IO, cast
from urllib.parse import urljoin, urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree as ET

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation, PathStep
from pyxsd.namespaces import XML_NS, NamespaceContext
from pyxsd.resource_policy import (
    ResourceData,
    ResourcePolicy,
    ResourcePolicyError,
    read_resource,
    reject_parser_override,
    source_identifier,
)
from pyxsd.resource_refs import (
    MEMORY_SOURCE,
    classify_resource,
    require_local_reference,
    resolve_reference,
    resource_base,
)
from pyxsd.schematron.errors import SchematronCompileError
from pyxsd.schematron.ir import (
    EXTENDS_NAME,
    INCLUDE_NAME,
    LIBRARY_NAME,
    P_NAME,
    RULE_NAME,
    SCHEMA_NAME,
    SCHEMATRON_NS,
    TITLE_NAME,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import SchematronBudgetCounter, SchematronCompileLimits, _stage_counter
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

__all__ = [
    "ResourceSource",
    "load_schema_source",
    "resolve_resources",
]

#: The source forms a Schematron load accepts.  An already-built Element is
#: deliberately rejected: it cannot carry policy parser evidence.
ResourceSource = str | os.PathLike[str] | IO[str] | IO[bytes]


def load_schema_source(
    source: ResourceSource,
    *,
    resource_policy: ResourcePolicy | None = None,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
) -> SourceSchema:
    """Admit one ISO Schematron schema and build its immutable source model.

    - ``source`` is a local path or a readable text/binary stream.  A remote
      reference requires an authorizing
      :class:`~pyxsd.resource_policy.ResourcePolicy`; without one it is a
      policy denial rather than a filesystem path.

    - ``resource_policy`` owns reading and parsing, including the source's
      canonical name.  Its parser is called once so its declaration posture
      applies; the returned tree is not used because the source model is built
      from the same admitted bytes.

    - ``xml_policy`` and ``xml_limits`` configure XML parsing only without a
      policy.  They cannot be combined with ``resource_policy``; that
      combination is rejected before any input is read, exactly as
      :meth:`pyxsd.relaxng.schema.RelaxNGSchema.compile` rejects it.

    The source must be well-formed XML whose root is a ``schema`` or
    ``library`` element in :data:`~pyxsd.schematron.ir.SCHEMATRON_NS`.  A
    library is admitted so later stages can include its fragments; it is not a
    standalone validation schema.  A malformed document or another root raises
    :class:`~pyxsd.schematron.errors.SchematronCompileError`.  A refused
    read, parser-policy denial, or structural XML budget raises
    :class:`~pyxsd.resource_policy.ResourcePolicyError`.
    """
    reject_parser_override(resource_policy, xml_policy, xml_limits)
    data = _admit(source, resource_policy)
    if resource_policy is not None:
        _check_policy_parse(data, resource_policy)
    index = _source_index(data, xml_policy, xml_limits)
    document_uri = _document_uri(data.source_id)
    document = XdmDocument.parse(
        data.content,
        source_index=index,
        source_name=data.source_id,
        document_uri=document_uri,
        base_uri=document_uri,
    )
    root = _require_supported_root(document)
    return SourceSchema(root=_wrap_element(root), resources=(document,))


def _admit(source: ResourceSource, policy: ResourcePolicy | None) -> ResourceData:
    """Read the source once through the authorized path."""
    if policy is not None:
        return read_resource(source, policy, purpose="schema")
    if isinstance(source, (str, os.PathLike)):
        requested = os.fspath(source)
        local = require_local_reference(resolve_reference(requested, base=None), purpose="schema")
        try:
            content = Path(local).read_bytes()
        except OSError as exc:
            raise SchematronCompileError(
                f"the Schematron schema could not be opened: {exc}"
            ) from exc
        return ResourceData(requested, content)
    name = source_identifier(source)
    payload = source.read()
    return ResourceData(
        name if name is not None else MEMORY_SOURCE,
        payload.encode("utf-8") if isinstance(payload, str) else payload,
    )


def _check_policy_parse(
    data: ResourceData,
    policy: ResourcePolicy,
    *,
    location: IssueLocation | None = None,
) -> None:
    """Let the trusted policy parse the admitted bytes before modeling them."""
    try:
        policy.parse(data, NamespaceContext())
    except ET.ParseError as exc:
        raise SchematronCompileError(
            f"{data.source_id}: the Schematron schema is not well-formed XML: {exc}",
            location=location,
        ) from exc


def _source_index(
    data: ResourceData,
    xml_policy: XmlParserPolicy | None,
    xml_limits: XmlLimits | None,
    *,
    location: IssueLocation | None = None,
) -> SourceIndex:
    """Index exactly the admitted bytes under the configured XML contract."""
    try:
        return SourceIndex(data.source_id, data.content, policy=xml_policy, limits=xml_limits)
    except ResourcePolicyError:
        raise
    except PyXSDError as exc:
        raise SchematronCompileError(
            f"the Schematron schema is not well-formed XML: {exc}",
            location=location,
        ) from exc


def _document_uri(source_id: str) -> str | None:
    """The document URI implied by a canonical source name, when it has one."""
    if source_id.startswith("<"):
        return None
    if classify_resource(source_id).kind == "remote":
        return source_id
    return Path(source_id).resolve().as_uri()


def _require_supported_root(document: XdmDocument) -> XdmNode:
    """Return an admitted schema or library root, or reject the document."""
    root = document.root_element
    if root.name in (SCHEMA_NAME, LIBRARY_NAME):
        return root
    raise SchematronCompileError(
        "expected a Schematron schema or library root "
        f"({SCHEMA_NAME} or {LIBRARY_NAME}), found {root.name!r}",
        location=root.source_location(),
    )


def _require_validation_root(root: SourceElement) -> None:
    """Reject a library root: it supplies definitions but validates nothing."""
    if root.element.name == LIBRARY_NAME:
        raise SchematronCompileError(
            "a Schematron library is not a standalone validation schema; "
            "include its definitions from a sch:schema",
            location=root.origin,
        )


def _wrap_element(element: XdmNode) -> SourceElement:
    """Wrap one XDM element and its element descendants without copying XML."""
    return SourceElement(
        element=element,
        base_uri=element.base_uri,
        language=_language(element),
        namespaces=dict(element.in_scope_namespaces),
        children=tuple(
            _wrap_element(child) for child in element.children if child.kind is NodeKind.ELEMENT
        ),
        origin=element.source_location(),
    )


def _language(element: XdmNode) -> str | None:
    """The nearest in-scope ``xml:lang`` value, honoring an empty reset."""
    node: XdmNode | None = element
    while node is not None:
        attribute = node.attribute(f"{{{XML_NS}}}lang")
        if attribute is not None:
            return attribute.string_value or None
        node = node.parent
    return None


@dataclass(frozen=True, slots=True)
class _LoadedResource:
    """One admitted dependency and its fully wrapped source tree."""

    identity: str
    document: XdmDocument
    root: SourceElement


_TargetKey = tuple[PathStep, ...] | None


class _ClosureResolver:
    """Resolve one schema's include and external-extends closure.

    The resolver keeps admitted documents by canonical identity, so a diamond
    include reads and retains one document once while every splice still
    produces its own immutable wrappers.  Cycles are checked against the
    active resolution stack only, with the referenced element as part of the
    identity, so the same document may supply two different fragments and a
    same-document fragment reference is not mistaken for a cycle.
    """

    def __init__(
        self,
        schema: SourceSchema,
        resource_policy: ResourcePolicy | None,
        counter: SchematronBudgetCounter,
        xml_policy: XmlParserPolicy | None,
        xml_limits: XmlLimits | None,
    ) -> None:
        self._schema = schema
        self._policy = resource_policy
        self._counter = counter
        self._xml_policy = xml_policy
        self._xml_limits = xml_limits
        self._documents: dict[str, _LoadedResource] = {}
        self._resources: list[XdmDocument] = []
        self._active: list[tuple[str, _TargetKey]] = []
        root_document = schema.root.element.document
        self._remember(root_document, schema.root)
        for document in schema.resources:
            if document is not root_document:
                self._remember(document, _wrap_element(document.root_element))

    def resolve(self) -> SourceSchema:
        """Return the fully inlined schema with every origin retained."""
        identity = _document_identity(self._schema.root.element.document)
        self._active.append((identity, None))
        try:
            root = self._reframe(
                self._schema.root,
                inherited_language=self._schema.root.language,
                charge=False,
                definition_parent=_element_name(self._schema.root),
            )
        finally:
            self._active.pop()
        return SourceSchema(root=root, resources=tuple(self._resources))

    def _remember(self, document: XdmDocument, root: SourceElement) -> _LoadedResource:
        identity = _document_identity(document)
        self._counter.consume("max_resources")
        loaded = _LoadedResource(identity, document, root)
        self._documents[identity] = loaded
        self._resources.append(document)
        return loaded

    def _reframe(
        self,
        wrapper: SourceElement,
        *,
        inherited_language: str | None,
        charge: bool,
        definition_parent: str | None = None,
    ) -> SourceElement:
        if charge:
            self._counter.consume("max_expanded_elements")
        declared, language = _declared_language(wrapper)
        if not declared:
            language = inherited_language
        children = self._expand_children(
            wrapper.children,
            context_language=language,
            charge=charge,
            definition_parent=definition_parent,
        )
        return SourceElement(
            element=wrapper.element,
            base_uri=wrapper.base_uri,
            language=language,
            namespaces=wrapper.namespaces,
            children=children,
            origin=wrapper.origin,
        )

    def _expand_children(
        self,
        children: tuple[SourceElement, ...],
        *,
        context_language: str | None,
        charge: bool,
        definition_parent: str | None,
    ) -> tuple[SourceElement, ...]:
        expanded: list[SourceElement] = []
        for child in children:
            name = child.element.name
            if name == INCLUDE_NAME:
                expanded.extend(
                    self._expand_include(
                        child,
                        context_language=context_language,
                        definition_parent=definition_parent,
                    )
                )
            elif name == EXTENDS_NAME and child.element.attribute("href") is not None:
                if definition_parent is not None:
                    expanded.extend(
                        self._expand_definition_extends(
                            child,
                            parent_kind=definition_parent,
                        )
                    )
                else:
                    expanded.extend(self._expand_rule_extends(child))
            else:
                expanded.append(
                    self._reframe(
                        child,
                        inherited_language=context_language,
                        charge=charge,
                    )
                )
        return tuple(expanded)

    def _expand_include(
        self,
        wrapper: SourceElement,
        *,
        context_language: str | None,
        definition_parent: str | None,
    ) -> tuple[SourceElement, ...]:
        href = _required_href(wrapper, "include")
        location, fragment = _split_reference(href)
        if not location and not fragment:
            raise SchematronCompileError(
                "a Schematron include must name a resource", location=wrapper.origin
            )
        loaded = self._load(location, base=_containing_base(wrapper), at=wrapper)
        target = self._target(loaded, fragment, at=wrapper)
        if not _element_name(target).startswith(f"{{{SCHEMATRON_NS}}}"):
            raise SchematronCompileError(
                "a Schematron include must target a Schematron element",
                location=wrapper.origin,
            )
        if _element_name(target) == SCHEMA_NAME:
            raise SchematronCompileError(
                "a whole schema cannot be included; include a fragment instead",
                location=wrapper.origin,
            )
        self._enter(loaded.identity, _target_key(target), wrapper)
        try:
            if _element_name(target) == LIBRARY_NAME:
                if definition_parent is None:
                    raise SchematronCompileError(
                        "a whole Schematron library may be included only at the "
                        "schema or library level",
                        location=wrapper.origin,
                    )
                return _without_prose(
                    self._expand_children(
                        target.children,
                        context_language=target.language,
                        charge=True,
                        definition_parent=LIBRARY_NAME,
                    )
                )
            return (
                self._reframe(
                    target,
                    inherited_language=context_language,
                    charge=True,
                ),
            )
        finally:
            self._active.pop()

    def _expand_definition_extends(
        self,
        wrapper: SourceElement,
        *,
        parent_kind: str,
    ) -> tuple[SourceElement, ...]:
        """Import a schema's or library's declarations at the top level."""
        href = _required_href(wrapper, "extends")
        if wrapper.element.attribute("rule") is not None:
            raise SchematronCompileError(
                "a Schematron extends cannot use both rule and href",
                location=wrapper.origin,
            )
        location, fragment = _split_reference(href)
        if not location and not fragment:
            raise SchematronCompileError(
                "a Schematron extends must name a resource", location=wrapper.origin
            )
        loaded = self._load(location, base=_containing_base(wrapper), at=wrapper)
        target = self._target(loaded, fragment, at=wrapper)
        target_kind = _element_name(target)
        if parent_kind == SCHEMA_NAME:
            if target_kind not in (SCHEMA_NAME, LIBRARY_NAME):
                raise SchematronCompileError(
                    "a schema extends must target a schema or library",
                    location=wrapper.origin,
                )
        elif target_kind != LIBRARY_NAME:
            raise SchematronCompileError(
                "a library extends must target a library",
                location=wrapper.origin,
            )
        self._enter(loaded.identity, _target_key(target), wrapper)
        try:
            return _without_prose(
                self._expand_children(
                    target.children,
                    context_language=target.language,
                    charge=True,
                    definition_parent=target_kind,
                )
            )
        finally:
            self._active.pop()

    def _expand_rule_extends(
        self,
        wrapper: SourceElement,
    ) -> tuple[SourceElement, ...]:
        """Splice one referenced rule's contents inside the current rule."""
        href = _required_href(wrapper, "extends")
        if wrapper.element.attribute("rule") is not None:
            raise SchematronCompileError(
                "a Schematron extends cannot use both rule and href",
                location=wrapper.origin,
            )
        location, fragment = _split_reference(href)
        if not location and not fragment:
            raise SchematronCompileError(
                "a Schematron extends must name a resource", location=wrapper.origin
            )
        loaded = self._load(location, base=_containing_base(wrapper), at=wrapper)
        target = self._target(loaded, fragment, at=wrapper)
        if _element_name(target) != RULE_NAME:
            raise SchematronCompileError(
                "an external Schematron extends must target a rule",
                location=wrapper.origin,
            )
        self._enter(loaded.identity, _target_key(target), wrapper)
        try:
            return self._expand_children(
                target.children,
                context_language=target.language,
                charge=True,
                definition_parent=None,
            )
        finally:
            self._active.pop()

    def _load(self, location: str, *, base: str, at: SourceElement) -> _LoadedResource:
        if not location:
            return self._documents[_document_identity(at.element.document)]
        requested = _resolve_href(location, base)
        existing = self._documents.get(requested)
        if existing is not None:
            return existing
        data = self._read(requested, at)
        identity = data.source_id
        existing = self._documents.get(identity)
        if existing is not None:
            self._documents[requested] = existing
            return existing
        if self._policy is not None:
            _check_policy_parse(data, self._policy, location=at.origin)
        # Without a policy the dependency is parsed under the root's own XML
        # contract, exactly as the root was; a policy's parse owns the bytes.
        index = _source_index(data, self._xml_policy, self._xml_limits, location=at.origin)
        document_uri = _document_uri(data.source_id)
        document = XdmDocument.parse(
            data.content,
            source_index=index,
            source_name=data.source_id,
            document_uri=document_uri,
            base_uri=document_uri,
        )
        self._counter.consume("max_resources")
        loaded = _LoadedResource(identity, document, _wrap_element(document.root_element))
        self._documents[identity] = loaded
        self._documents[requested] = loaded
        self._resources.append(document)
        return loaded

    def _read(self, requested: str, at: SourceElement) -> ResourceData:
        if self._policy is not None:
            return read_resource(requested, self._policy, purpose="schema", base=_policy_base(at))
        local = require_local_reference(requested, purpose="schema")
        try:
            content = Path(local).read_bytes()
        except OSError as exc:
            raise SchematronCompileError(
                f"the included Schematron resource could not be opened: {exc}",
                location=at.origin,
            ) from exc
        return ResourceData(local, content)

    def _target(
        self,
        loaded: _LoadedResource,
        fragment: str,
        *,
        at: SourceElement,
    ) -> SourceElement:
        if not fragment:
            return loaded.root
        target = _find_by_id(loaded.root, fragment)
        if target is None:
            raise SchematronCompileError(
                f"no Schematron element with id {fragment!r} was found in {loaded.identity}",
                location=at.origin,
            )
        return target

    def _enter(self, identity: str, target: _TargetKey, wrapper: SourceElement) -> None:
        key = (identity, target)
        if key in self._active:
            raise SchematronCompileError(
                f"a Schematron resource cycle was detected for {identity}",
                location=wrapper.origin,
            )
        self._active.append(key)


def resolve_resources(
    schema: SourceSchema,
    *,
    resource_policy: ResourcePolicy | None = None,
    limits: SchematronCompileLimits | None = None,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
    counter: SchematronBudgetCounter | None = None,
) -> SourceSchema:
    """Resolve ``sch:include`` and external ``sch:extends`` references.

    ``schema`` is the immutable source model produced by
    :func:`load_schema_source`.  The returned schema is standalone: every
    included element is spliced in place, an included ``sch:library`` supplies
    its declaration contents, and a top-level external extends is replaced by
    the referenced schema's or library's declaration contents.  A rule-level
    external extends is replaced by the referenced rule's contents.  Spliced
    wrappers retain the XDM node, source origin, namespace context, and
    effective base URI from the resource that supplied them.  A whole
    library's or top-level extends target's own ``sch:title`` and ``sch:p``
    are prose about that declaration, not declarations to import, so they are
    never spliced into the importing schema root; container and rule titles
    are ordinary content and remain.  A contents-only
    splice (whole library, top-level extends, or rule-level extends) gives its
    children the referenced declaration's language; if that declaration has no
    language, the children have none.  A fragment include splices the element
    itself and inherits the inclusion point's language when the element
    declares none.  An explicit child ``xml:lang=""`` remains a reset in every
    case.  ``resources`` names each admitted document once, in depth-first load
    order.

    ``resource_policy`` authorizes every nested read; admitting the root does
    not authorize a dependency.  Each nested read names the canonical identity
    of the containing document as its base, so a policy that distinguishes
    roots from dependencies sees every include and external extends as a
    dependency of the resource that referenced it.  A denied nested read raises
    :class:`~pyxsd.resource_policy.ResourcePolicyError`, an unresolved
    reference or cycle raises
    :class:`~pyxsd.schematron.errors.SchematronCompileError`, and an exhausted
    budget raises :class:`~pyxsd.schematron.errors.SchematronLimitError`.

    ``xml_policy`` and ``xml_limits`` are the root's own XML parser contract
    and apply to every dependency parsed without a resource policy, exactly
    as :class:`~pyxsd.relaxng.resources.ResourceLoader` carries them: a root
    that passes its bound does not admit an include or external extends that
    exceeds the depth, element, or byte limit or violates the parser policy.
    They cannot be combined with ``resource_policy``; that combination is
    rejected before any input is read, and a policy's own ``parse`` is then
    the only parser applied to the bytes it admitted.

    ``limits.max_resources`` counts the root and every newly retained
    dependency.  ``limits.max_expanded_elements`` counts each element spliced
    by an include or an external extends, including elements produced by a
    nested expansion, but not the original root tree.

    ``counter`` shares one compile-stage counter with the abstract expansion
    that follows, so ``max_expanded_elements`` then bounds the elements both
    stages produce together instead of restarting between them.  Supply
    either ``limits`` or ``counter``, never both.
    """
    reject_parser_override(resource_policy, xml_policy, xml_limits)
    counter = _stage_counter(limits, counter, "compile")
    resolver = _ClosureResolver(schema, resource_policy, counter, xml_policy, xml_limits)
    return resolver.resolve()


def _document_identity(document: XdmDocument) -> str:
    """Return the canonical resource identity of one admitted document."""
    identity = resource_base(document.source_name)
    return identity if identity is not None else document.source_name


def _element_name(wrapper: SourceElement) -> str:
    """The expanded name of an element wrapper."""
    return cast(str, wrapper.element.name)


def _without_prose(children: tuple[SourceElement, ...]) -> tuple[SourceElement, ...]:
    """Drop an imported declaration's own ``sch:title``/``sch:p`` prose.

    A whole library or the target of a top-level ``extends`` supplies
    declarations, not the importing schema's identity.  The 2025 grammar
    permits ``title`` and ``p`` at the schema root, but those describe the
    resource that authored them; splicing them would let a library title become
    the schema title and would make the result depend on where the import
    appeared relative to the schema's own title.  Container and rule titles are
    unaffected because they are not direct children of the imported root.
    """
    return tuple(child for child in children if _element_name(child) not in (TITLE_NAME, P_NAME))


def _declared_language(wrapper: SourceElement) -> tuple[bool, str | None]:
    """Return whether ``xml:lang`` is declared and its effective value."""
    attribute = wrapper.element.attribute(f"{{{XML_NS}}}lang")
    if attribute is None:
        return False, None
    return True, attribute.string_value or None


def _containing_base(wrapper: SourceElement) -> str:
    """The base a relative reference written on *wrapper* resolves against."""
    if wrapper.base_uri is not None:
        return wrapper.base_uri
    return _document_identity(wrapper.element.document)


def _policy_base(wrapper: SourceElement) -> str:
    """The policy base for a dependency referenced on *wrapper*'s document.

    A policy must see a dependency as a dependency, so its base is the
    canonical identity of the containing document exactly as that policy
    admitted it.  It is never the XDM ``file`` URI of the referencing element,
    which carries ``xml:base`` fixup, and it is never omitted: without a base
    the built-in remote policy would authorize the read as a fresh root and
    reset the closure's budgets.  An anonymous stream contributes its
    ``<memory>`` identity, the base :func:`~pyxsd.resource_refs.resource_base`
    defines for it, so its dependencies are dependencies in any policy scope.
    """
    return _document_identity(wrapper.element.document)


def _split_reference(href: str) -> tuple[str, str]:
    """Split one href into its resource location and optional fragment."""
    location, _, fragment = href.partition("#")
    return location, fragment


def _resolve_href(location: str, base: str) -> str:
    """Resolve one authored href against the base URI of its resource.

    The result is a resolved reference, not yet a policy-canonical identity:
    the resource policy, when present, decides that identity when it reads the
    reference.  An effective XDM base URI is normally a ``file`` or remote URI,
    where RFC 3986 joining gives directory semantics for a trailing slash.  A
    canonical local path is resolved with the shared reference helper, which
    keeps a relative reference relative to the containing document.  A remote
    result is retained as a URI so the policy, or the local-only denial,
    decides whether it may be read.
    """
    parts = urlsplit(base)
    if parts.scheme == "file" and not parts.netloc and not parts.query and not parts.fragment:
        joined_text = urljoin(base, location)
        joined = urlsplit(joined_text)
        if joined.scheme != "file" or joined.netloc or joined.query or joined.fragment:
            return joined_text
        return str(Path(url2pathname(joined.path)).resolve())
    return resolve_reference(location, base=base)


def _required_href(wrapper: SourceElement, kind: str) -> str:
    """Return a non-empty href, or raise a compile error at the element."""
    attribute = wrapper.element.attribute("href")
    href = "" if attribute is None else attribute.string_value.strip()
    if not href:
        raise SchematronCompileError(
            f"a Schematron {kind} requires a non-empty href", location=wrapper.origin
        )
    return href


def _target_key(wrapper: SourceElement) -> _TargetKey:
    """Identify one referenced element inside its resource for cycle checks."""
    origin = wrapper.origin
    return None if origin is None else origin.path


def _find_by_id(root: SourceElement, identifier: str) -> SourceElement | None:
    """Find the first Schematron element carrying *identifier* in document order."""
    xml_id = f"{{{XML_NS}}}id"
    stack = [root]
    while stack:
        wrapper = stack.pop()
        element = wrapper.element
        if _element_name(wrapper).startswith(f"{{{SCHEMATRON_NS}}}"):
            for name in (xml_id, "id"):
                attribute = element.attribute(name)
                if attribute is not None and attribute.string_value == identifier:
                    return wrapper
        stack.extend(reversed(wrapper.children))
    return None
