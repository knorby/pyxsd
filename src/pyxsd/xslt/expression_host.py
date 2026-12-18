"""XSLT expression evaluation for host languages that run no transformation.

A native validator evaluates XPath queries and matches XSLT patterns against
XDM documents without templates, modes, or result trees. It still needs the
processor's versioned static contexts, context functions such as ``current()``,
the pattern matcher, document resources, and the execution budget. This module
is the one seam between such a host and the XSLT processor; Schematron is the
first.

The seam has two halves. An immutable :class:`XsltExpressionHost` compiles
expressions and patterns under one XSLT language profile and may be shared.
Each validation opens its own :class:`XsltExpressionSession`, which owns every
piece of mutable evaluation state. Host code imports this module directly and
never constructs an expression environment, a pattern matcher, or an
invocation. The module is internal to ``pyxsd.xslt`` and is not part of the
package's public API.

A host language may carry top-level XSLT declarations. The host copies them
into one in-memory ``xsl:transform`` module and compiles that with the
processor, so keys, stylesheet functions, global variables and parameters,
decimal formats, accumulators, imported schemas, and templates behave exactly
as they do in a stylesheet. The module exists only in memory and is never read
through a resource policy; the modules it imports or includes are ordinary
loads that the policy governs, and the packages it uses come from the host's
package resolver.

A validation can also supply values for the library's external parameters and
evaluate attribute and text value templates. Those handles compile through the
processor's value-template and sequence-type compilers, and a session owns the
parameter bindings and template evaluation state, so neither crosses a
validation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import count
from types import MappingProxyType
from typing import Any, Literal, TypeAlias, cast

from elementpath.helpers import is_ncname

from pyxsd.locations import IssueLocation
from pyxsd.namespaces import XML_NS, XSD_NS
from pyxsd.resource_policy import ResourcePolicy, ResourcePolicyError
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm import XdmItem, XdmSequence, as_xdm
from pyxsd.xdm.nodes import NodeKind, XdmAnnotation, XdmDocument, XdmNode
from pyxsd.xpath.engine import CompiledExpression, _expanded_variable_name
from pyxsd.xpath.environment import Focus, XPathStaticContext
from pyxsd.xslt.compiler.components import Component, Signature
from pyxsd.xslt.compiler.context import XSLT_NS, StaticContext, StaticVariable
from pyxsd.xslt.compiler.expressions import (
    CompiledSequenceType,
    CompiledValueTemplate,
    compile_avt,
    compile_sequence_type,
    compile_tvt,
    compile_xpath,
)
from pyxsd.xslt.compiler.instructions import normalize_element
from pyxsd.xslt.compiler.modules import ModuleLoader
from pyxsd.xslt.compiler.packages import PackageResolver
from pyxsd.xslt.compiler.pattern_syntax import _CURRENT_VARIABLE
from pyxsd.xslt.compiler.patterns import CompiledPattern, PatternMatcher, compile_pattern
from pyxsd.xslt.compiler.static import StaticPreprocessor
from pyxsd.xslt.errors import (
    UNSUPPORTED_FEATURE_CODE,
    XsltDynamicError,
    XsltError,
    XsltStaticError,
    is_budget_alarm,
)
from pyxsd.xslt.processor import (
    _PROCESSOR_LANGUAGES,
    CompiledStylesheet,
    XsltProcessor,
    _context_for,
    _Invocation,
    _InvocationOptions,
)
from pyxsd.xslt.runtime.builder import AttributeName, _NodeFactory, build_result_tree
from pyxsd.xslt.runtime.context import EvaluationContext
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits, resource_error
from pyxsd.xslt.runtime.instructions import _effective_boolean
from pyxsd.xslt.runtime.resources import (
    _UNSET,
    DocumentResources,
    _DocumentPolicy,
    resolve_document_uri,
)

__all__ = [
    "HostScope",
    "HostedAttributeValueTemplate",
    "HostedExpression",
    "HostedNodeBuilder",
    "HostedPattern",
    "HostedSequenceType",
    "HostedTextValueTemplate",
    "HostedValueTemplate",
    "LanguageVersion",
    "XsltExpressionHost",
    "XsltExpressionSession",
    "expand_parameter_name",
]

#: The XSLT language profiles a host can select, each paired with the XPath
#: version the processor normatively binds to it.
LanguageVersion: TypeAlias = Literal["1.0", "2.0", "3.0"]

#: Source name of the library module, which exists only in memory.
_LIBRARY_SOURCE = "<library>"


class HostedNodeBuilder:
    """Build detached literal sequence-constructor content for a host language.

    A host language can bind untyped element content as a document fragment and
    typed element content as parentless literal-result items.  This facade is
    the only way such a host constructs those nodes: it owns the XSLT builder's
    node factory, so the host never imports private processor internals.

    ``element`` returns a node not yet attached to a tree; ``append`` attaches
    children, ``finish`` finalizes one element-rooted tree so it can be reached
    by XPath, and :meth:`result_tree` wraps already-built items in one document.
    Literal attributes keep their lexical prefix through ``(name, prefix,
    value)`` triples.  Namespaces are supplied as a prefix-to-URI mapping.
    """

    __slots__ = ("_factory",)

    def __init__(self, *, base_uri: str | None = None) -> None:
        self._factory = _NodeFactory(base_uri=base_uri)

    def text(self, value: str, *, base_uri: str | None = None) -> XdmNode:
        """Construct one parentless text node."""
        return self._factory.text(value, base_uri=base_uri)

    def element(
        self,
        name: str,
        *,
        attributes: Iterable[tuple[str, str, str]] = (),
        namespaces: Mapping[str, str] | None = None,
        base_uri: str | None = None,
        prefix: str = "",
    ) -> XdmNode:
        """Construct one element with ``(expanded_name, prefix, value)`` attributes."""
        return self._factory.element(
            name,
            attributes=tuple(
                (AttributeName(attribute, lexical_prefix), value)
                for attribute, lexical_prefix, value in attributes
            ),
            namespaces=namespaces,
            base_uri=base_uri,
            prefix=prefix,
        )

    def append(self, parent: XdmNode, child: XdmNode) -> None:
        """Attach an already-constructed node to *parent*."""
        self._factory.attach_node(parent, child)

    def finish(self, element: XdmNode) -> XdmNode:
        """Finalize one completed element-rooted literal tree."""
        return self._factory.finalize_root(element)

    @staticmethod
    def result_tree(children: Iterable[XdmNode], *, base_uri: str | None = None) -> XdmDocument:
        """Build one document from XDM items without reparsing."""
        return build_result_tree(children, base_uri=base_uri)


#: Top-level XSLT declarations the library carries. Each is observable by a
#: hosted expression (a key, a function, a global, a decimal format, an
#: accumulator) or composes the library (``xsl:import``, ``xsl:include``,
#: ``xsl:use-package``, ``xsl:import-schema``).  ``xsl:template`` is admitted
#: in XSLT 2.0 and 3.0, where a hosted stylesheet function can call a named
#: template or apply templates to a supplied node.  A native 1.0 host has no
#: stylesheet functions and no other hosted entry into a template, so it is
#: rejected there.  Anything else would only be compiled or ignored, because
#: nothing evaluates it, so the host rejects it instead.
_LIBRARY_DECLARATIONS = frozenset(
    {
        "accumulator",
        "decimal-format",
        "function",
        "import",
        "import-schema",
        "include",
        "key",
        "param",
        "template",
        "use-package",
        "variable",
    }
)

_TRANSFORM = f"{{{XSLT_NS}}}transform"
_UNTYPED_ATOMIC = f"{{{XSD_NS}}}untypedAtomic"
_ATTRIBUTE_ANNOTATION = XdmAnnotation(_UNTYPED_ATOMIC, None)


@dataclass(frozen=True, slots=True)
class HostScope:
    """The static context of one lexical position in a host document.

    ``namespaces`` are the namespace declarations in scope for the query,
    ``variable_names`` the variables it may reference, and ``base_uri`` the
    base URI for resolving relative document references. A ``None`` base URI
    inherits the host's. The built-in XSLT prefixes (``xs``, ``fn``, ``xsl``,
    ``xml``, and the rest) are in scope everywhere, as they are in a
    stylesheet.

    The host library's global variables and stylesheet functions are visible
    without being declared here. A name in ``variable_names`` that is also a
    library global shadows it inside the scope; without a supplied value that
    name is an unbound-variable error, never the global's value.
    """

    namespaces: Mapping[str, str] = field(default_factory=dict)
    variable_names: frozenset[str] = frozenset()
    base_uri: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.namespaces, Mapping):
            raise TypeError("scope namespaces must be a mapping")
        if isinstance(self.variable_names, str):
            raise TypeError("scope variable names must be a collection of names, not a string")
        object.__setattr__(self, "namespaces", MappingProxyType(dict(self.namespaces)))
        object.__setattr__(self, "variable_names", frozenset(self.variable_names))


@dataclass(frozen=True, slots=True)
class HostVariable:
    """One caller-supplied library global variable declaration.

    ``select`` is the XPath expression evaluated for the variable's
    value in the library module. ``namespaces`` are the prefix bindings
    in scope at the declaration's lexical position (they win over the
    host-wide ``namespaces`` supplied to :meth:`XsltExpressionHost.compile`
    for the same prefix), ``as_type`` is an optional sequence-type
    declaration carried onto the synthesized ``xsl:variable``, and
    ``base_uri`` is the declaration's base for relative references in
    ``select``. Carrying the declaration's own lexical context is
    required: a bare select string moved into the library would resolve
    its prefixes, types, and relative references in the wrong scope.
    """

    name: str
    select: str
    namespaces: Mapping[str, str] = field(default_factory=dict)
    as_type: str | None = None
    base_uri: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not isinstance(self.select, str):
            raise TypeError("host variable name and select must be strings")
        if not isinstance(self.namespaces, Mapping):
            raise TypeError("host variable namespaces must be a mapping")
        object.__setattr__(self, "namespaces", MappingProxyType(dict(self.namespaces)))


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedExpression:
    """One XPath expression compiled by an :class:`XsltExpressionHost`.

    The handle is immutable and shareable, and is meaningful only to a session
    of the host that compiled it. Two handles never compare equal: identity is
    their only equality. ``locals`` holds the expanded names the scope
    declared, so a session never substitutes a library global for one of them.
    """

    source: str
    compiled: CompiledExpression
    host: XsltExpressionHost
    locals: frozenset[str] = frozenset()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedPattern:
    """One XSLT pattern compiled by an :class:`XsltExpressionHost`.

    The handle is immutable and shareable like :class:`HostedExpression`, and
    is valid only with a session of its own host. Its compiled pattern holds
    no evaluation state; each session keeps its own matcher for it.
    ``locals`` holds the expanded names the scope declared, so a session never
    exempts one of them as a library global.
    """

    source: str
    compiled: CompiledPattern
    host: XsltExpressionHost
    locals: frozenset[str] = frozenset()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedAttributeValueTemplate:
    """One XSLT attribute value template compiled by a host.

    The handle is immutable and shareable like :class:`HostedExpression`, and
    is valid only with a session of its own host. ``locals`` holds the expanded
    names the scope declared, so the session never substitutes a library global
    for one of them.
    """

    source: str
    compiled: CompiledValueTemplate
    host: XsltExpressionHost
    locals: frozenset[str] = frozenset()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedTextValueTemplate:
    """One XSLT text value template compiled by a host.

    ``compiled.expand_text`` records whether the source expands at all. A
    template compiled without expansion is a literal string, as it is in a
    stylesheet. The handle is otherwise identical to
    :class:`HostedAttributeValueTemplate`.
    """

    source: str
    compiled: CompiledValueTemplate
    host: XsltExpressionHost
    locals: frozenset[str] = frozenset()

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


#: Any hosted value-template handle a session can evaluate.
HostedValueTemplate: TypeAlias = HostedAttributeValueTemplate | HostedTextValueTemplate


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedSequenceType:
    """One XPath sequence type compiled by a host.

    The handle is immutable and shareable, and is valid only with a session of
    its own host. A session coerces a host value with it through the processor's
    function-conversion rules; the handle itself holds no evaluation state.
    ``location`` is the optional source occurrence a caller supplies, so a
    coercion failure carries structured provenance for that declaration.
    """

    source: str
    compiled: CompiledSequenceType
    host: XsltExpressionHost
    location: IssueLocation | None = None

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


def expand_parameter_name(name: str, namespaces: Mapping[str, str]) -> str:
    """Return the expanded name of one external stylesheet parameter key.

    Accepted spellings are the ones the rest of the XSLT surface accepts: a
    Clark name ``{uri}local``, an EQName ``Q{uri}local``, or a lexical QName
    whose prefix *namespaces* binds. An unprefixed lexical name, a lexical
    prefix bound to the empty URI, and the empty URI form ``Q{}local`` all
    denote a name in no namespace. The result is the Clark form the processor
    uses for component identity, or the bare local name when the namespace is
    empty.

    A non-string, an empty or malformed name, and an unbound prefix raise
    :class:`TypeError` or :class:`ValueError` rather than leaving an
    unresolvable key for later lookup.
    """
    if not isinstance(name, str):
        raise TypeError("a parameter name must be a string")
    if not name:
        raise ValueError("a stylesheet parameter name must not be empty")
    if name.startswith("Q{"):
        close = name.find("}")
        if close < 0:
            raise ValueError(f"the parameter name {name!r} is not a valid EQName")
        return _expanded_parameter_name(name[2:close], name[close + 1 :], name)
    if name.startswith("{"):
        close = name.find("}")
        if close < 0:
            raise ValueError(f"the parameter name {name!r} is not a valid Clark name")
        return _expanded_parameter_name(name[1:close], name[close + 1 :], name)
    prefix, separator, local = name.partition(":")
    if not separator:
        if not is_ncname(name):
            raise ValueError(f"the parameter name {name!r} is not an NCName")
        return name
    if not prefix or not local or not is_ncname(prefix) or not is_ncname(local):
        raise ValueError(f"the parameter name {name!r} is not a valid QName")
    try:
        uri = namespaces[prefix]
    except KeyError as error:
        raise ValueError(f"the parameter name {name!r} uses an unbound prefix") from error
    return _expanded_parameter_name(uri, local, name)


def _expanded_parameter_name(uri: str, local: str, source: str) -> str:
    """Return one already-split expanded parameter name."""
    if not is_ncname(local):
        raise ValueError(f"the parameter name {source!r} does not end in an NCName")
    return local if not uri else f"{{{uri}}}{local}"


@dataclass(frozen=True, slots=True)
class XsltExpressionHost:
    """An immutable XSLT evaluation context shared by any number of sessions.

    Create one with :meth:`compile`. The host holds the processor identity of
    its XSLT ``version``, the compiled XSLT library module, and the default
    ``base_uri``. It holds no evaluation state, so one host serves sequential
    and concurrent validations alike.
    """

    version: LanguageVersion
    base_uri: str | None
    _stylesheet: CompiledStylesheet
    _library: StaticContext
    _item_sequence: CompiledSequenceType

    @classmethod
    def compile(
        cls,
        declarations: Sequence[XdmNode] = (),
        *,
        version: LanguageVersion,
        base_uri: str | None = None,
        resource_policy: ResourcePolicy | None = None,
        resolver: PackageResolver | None = None,
        namespaces: Mapping[str, str] | None = None,
        variables: Iterable[HostVariable] | None = None,
    ) -> XsltExpressionHost:
        """Compile the XSLT library of a host and return its expression host.

        *version* selects the XSLT language profile (``"1.0"``, ``"2.0"``, or
        ``"3.0"``) and with it the XPath grammar, function surface, and
        compatibility rules of every expression and pattern. Any other value
        raises :class:`ValueError`.

        *declarations* are top-level ``xsl:*`` declaration elements:
        ``xsl:key``, ``xsl:function``, ``xsl:variable``, ``xsl:param``,
        ``xsl:decimal-format``, ``xsl:accumulator``, ``xsl:import-schema``,
        ``xsl:template``, and the declarations that compose the library
        (``xsl:import``, ``xsl:include``, ``xsl:use-package``). They are copied
        into one in-memory ``xsl:transform`` module that keeps their namespace
        bindings, base URIs, and source locations, and the processor compiles
        that module under *version*. A static error inside a declaration
        therefore reports the element's position in its own document, and a
        declaration the selected profile does not define (``xsl:accumulator``
        under 2.0 or ``xsl:import-schema`` under 1.0, for instance) fails as it
        fails in a stylesheet. ``xsl:template`` is admitted only where a
        hosted function can reach it (2.0 and 3.0); a native 1.0 host rejects
        it as unreachable instead of accepting an inert declaration.

        The library root also binds every prefix the declarations had in
        scope. A hosted expression's ``key()`` name is expanded with that
        expression's own scope namespaces, so a scope binding selects the
        declaration whose prefix maps to that namespace even when several
        declarations reuse one prefix for different namespaces.

        Any other element is rejected rather than ignored. One in the XSLT
        namespace raises :class:`~pyxsd.xslt.errors.XsltStaticError` with
        :data:`~pyxsd.xslt.errors.UNSUPPORTED_FEATURE_CODE` and the
        declaration's own location, and anything that is not an XSLT element
        raises :class:`TypeError`.

        *resolver* registers the library packages that ``xsl:use-package`` may
        name; without one no package name resolves. Those packages arrive
        already loaded.

        *base_uri* is the default base URI of every scope that names none.
        *resource_policy* authorizes the modules the declarations import or
        include and, in a session that supplies no policy of its own, the
        documents that session loads. The in-memory library module is never
        read through it.

        *namespaces* supplies additional prefix bindings (for example a
        Schematron schema's ``sch:ns`` declarations) for prefixes the
        declarations did not already have in scope. They bind on the
        library root only; a declaration's own in-scope binding for the
        same prefix still wins inside that declaration.

        *variables* supplies additional global variables as
        :class:`HostVariable` declarations (for example a Schematron
        schema's global ``sch:let`` declarations, carrying their own
        lexical namespace/type/base context). Each becomes an
        ``xsl:variable`` of the library module, visible to declarations
        and hosted expressions alike; a scope variable of the same name
        still shadows it in a hosted expression.
        """
        if version not in _PROCESSOR_LANGUAGES:
            raise ValueError(f"unsupported XSLT version {version!r}")
        processor = XsltProcessor(
            language=version,
            xpath=_PROCESSOR_LANGUAGES[version],
            resource_policy=resource_policy,
            resolver=resolver,
        )
        stylesheet, library = _compile_library(
            processor, declarations, version, namespaces, variables
        )
        return cls(
            version=version,
            base_uri=base_uri,
            _stylesheet=stylesheet,
            _library=library,
            _item_sequence=compile_sequence_type("item()*", library),
        )

    def expression(self, source: str, *, scope: HostScope) -> HostedExpression:
        """Compile the XPath *source* in *scope*.

        An empty or invalid expression, an unbound namespace prefix, or a
        reference to a variable outside ``scope.variable_names`` and the
        library's globals raises :class:`~pyxsd.xslt.errors.XsltStaticError`.
        A scope variable shadows the library global of the same name.
        """
        static = self._static_context(scope)
        return HostedExpression(source, compile_xpath(source, static), self, _scope_locals(scope))

    def pattern(self, source: str, *, scope: HostScope) -> HostedPattern:
        """Compile the XSLT pattern *source* in *scope*.

        A static failure is reported as :meth:`expression` reports one.
        """
        static = self._static_context(scope)
        return HostedPattern(source, compile_pattern(source, static), self, _scope_locals(scope))

    def attribute_value_template(
        self, source: str, *, scope: HostScope
    ) -> HostedAttributeValueTemplate:
        """Compile the attribute value template *source* in *scope*.

        Literal text, escaped braces, and ``{expression}`` parts follow XSLT
        attribute value template rules. An unescaped ``}``, an invalid
        expression, or an unbound variable raises
        :class:`~pyxsd.xslt.errors.XsltStaticError` exactly as it does in a
        stylesheet.
        """
        static = self._static_context(scope)
        return HostedAttributeValueTemplate(
            source, compile_avt(source, static), self, _scope_locals(scope)
        )

    def text_value_template(
        self, source: str, *, scope: HostScope, expand_text: bool | None = None
    ) -> HostedTextValueTemplate:
        """Compile the text value template *source* in *scope*.

        *expand_text* selects whether the text expands: ``None`` uses the
        scope's effective ``expand-text`` (off by default), ``False`` keeps the
        whole source literal, and ``True`` applies text value template rules.
        A non-boolean value raises :class:`ValueError`; a static template
        failure is reported as :meth:`expression` reports one.
        """
        static = self._static_context(scope)
        return HostedTextValueTemplate(
            source, compile_tvt(source, static, expand_text=expand_text), self, _scope_locals(scope)
        )

    def sequence_type(
        self, source: str, *, scope: HostScope, location: IssueLocation | None = None
    ) -> HostedSequenceType:
        """Compile the XPath SequenceType *source* in *scope*.

        The result is a handle a session of this host coerces host values with.
        An unknown type name, an unbound prefix, or malformed syntax raises
        :class:`~pyxsd.xslt.errors.XsltStaticError`. *location* is the caller's
        source occurrence for the declaration that owns the type; a coercion
        failure carries it as structured provenance.
        """
        static = self._static_context(scope)
        return HostedSequenceType(
            source,
            compile_sequence_type(source, static, location=location),
            self,
            location,
        )

    def session(
        self,
        primary: XdmDocument,
        *,
        resource_policy: ResourcePolicy | None = None,
        limits: ExecutionLimits | None = None,
        inherit_policy: bool = True,
        parameters: Mapping[str, Any] | None = None,
    ) -> XsltExpressionSession:
        """Open one evaluation session over the *primary* document.

        The primary document becomes the global context item that XSLT
        declarations evaluate against. When it has a document URI it is also
        registered under it, so ``doc()`` of that URI selects the supplied
        nodes. It is used as supplied and is never parsed or validated again;
        anything else raises :class:`TypeError`.

        ``limits`` bounds the session's work and ``None`` leaves the XSLT
        defaults in effect. A ``resource_policy`` authorizes the documents
        this session loads and replaces the host's policy for this session;
        ``None`` keeps the host's policy. ``inherit_policy=False`` also drops
        the host's policy when no session policy is supplied, so the session
        reaches only local files. A host language that validates a later
        request uses it to prevent compile-time authority from authorizing
        validation-time reads.

        ``parameters`` supplies values for the library's external ``xsl:param``
        declarations. A key is a Clark name ``{uri}local``, an EQName
        ``Q{uri}local``, or a lexical QName resolved by the library's namespace
        bindings, exactly as :func:`expand_parameter_name` defines. A value is
        any host value :func:`pyxsd.xdm.as_xdm` accepts. Supplied values are
        converted to each declaration's ``as`` sequence type before the session
        exists, so an invalid type or cardinality raises the processor's
        ``XTTE0590``. An unknown or duplicate name, a static parameter, and a
        non-mapping or non-string key raise :class:`ValueError` or
        :class:`TypeError`; a missing required parameter raises
        :class:`~pyxsd.xslt.errors.XsltError` with ``XTDE0050``. Omitted
        defaulted parameters keep their declared default. Every session owns
        its own bindings, so no value reaches another validation.
        """
        if not isinstance(primary, XdmDocument):
            raise TypeError("the primary document must be an XdmDocument")
        bindings = self._parameter_bindings(parameters)
        stylesheet = self._stylesheet
        if resource_policy is not None or not inherit_policy:
            # One processor snapshot carries the session's policy, so every
            # resource decision the invocation makes reads it. A host policy
            # admits remote documents through its separate remote slot, so an
            # explicit session policy fills both and an absent one clears both.
            stylesheet = replace(
                stylesheet,
                processor=replace(
                    stylesheet.processor,
                    resource_policy=resource_policy,
                    remote_resource_policy=resource_policy,
                ),
            )
        supplied_parameters = MappingProxyType(
            {
                (component.owner, expanded): value
                for expanded, (component, value) in bindings.items()
            }
        )
        # Nothing executes this entry. Any entry except a mode's makes the
        # invocation select accumulators from the global context item.
        options = _InvocationOptions(
            global_context_item=primary,
            initial_match_selection=(),
            template=None,
            mode=None,
            function=None,
            function_arguments=(),
            template_parameters={},
            tunnel_parameters={},
            parameters=supplied_parameters,
            output_uri=None,
            delivery="raw",
            entry="function",
        )
        invocation = _Invocation(stylesheet, options, budget=ExecutionBudget(limits))
        if bindings:
            converted = MappingProxyType(
                {
                    (component.owner, expanded): invocation._coerce(
                        value,
                        None if component.signature is None else component.signature.sequence_type,
                        code="XTTE0590",
                        label=f"global parameter {expanded!r}",
                        package_name=component.owner,
                    )
                    for expanded, (component, value) in bindings.items()
                }
            )
            invocation.options = replace(invocation.options, parameters=converted)
        uri = primary.document_uri
        if uri is not None:
            invocation.documents[uri] = primary
        # The invocation's resolver re-reads a held document whenever an
        # application policy exists. The supplied primary must stay the tree
        # the caller sees, so the session's resolver never reads it again.
        resources = _SessionResources.over(
            invocation.document_resources, supplied=() if uri is None else (uri,)
        )
        invocation.document_resources = resources
        return XsltExpressionSession(self, invocation, resources)

    def _parameter_bindings(
        self, parameters: Mapping[str, Any] | None
    ) -> dict[str, tuple[Component, XdmSequence]]:
        """Validate *parameters* and return each expanded name's declaration and value.

        Only this library's own or accepted visible ``xsl:param`` components can
        be supplied. The check happens once per session, before any expression
        or global is evaluated, so unknown names, duplicate expanded names,
        static declarations, and missing required values never reach a
        validation. Under XSLT 3.0 an ``xsl:param`` with a declared sequence
        type that does not admit the empty sequence and has no default is
        implicitly mandatory; XSLT 2.0 defines no such requirement, so the same
        declaration stays optional there.
        """
        if parameters is None:
            parameters = {}
        elif not isinstance(parameters, Mapping):
            raise TypeError("parameters must be a mapping or None")
        components = self._parameter_components()
        bindings: dict[str, tuple[Component, XdmSequence]] = {}
        spellings: dict[str, str] = {}
        for key, value in parameters.items():
            if not isinstance(key, str):
                raise TypeError("parameter names must be strings")
            expanded = expand_parameter_name(key, self._stylesheet.package.namespaces)
            if expanded in spellings:
                raise ValueError(
                    f"duplicate stylesheet parameter {expanded!r} supplied as "
                    f"{spellings[expanded]!r} and {key!r}"
                )
            spellings[expanded] = key
            component = components.get(expanded)
            if component is None:
                raise ValueError(f"unknown stylesheet parameter {key!r}")
            if _is_static_parameter(component):
                raise ValueError(
                    f"the stylesheet parameter {key!r} is static and cannot be supplied "
                    "at validation time"
                )
            bindings[expanded] = (component, as_xdm(value))
        for expanded, component in components.items():
            signature = cast(Signature, component.signature)
            if (
                not _is_static_parameter(component)
                and expanded not in bindings
                and (
                    signature.required
                    or (
                        self.version == "3.0"
                        and _is_implicitly_mandatory(
                            component, cast(CompiledSequenceType, signature.sequence_type)
                        )
                    )
                )
            ):
                raise XsltError(
                    f"the required stylesheet parameter {expanded!r} was not supplied",
                    code="XTDE0050",
                )
        return bindings

    def _parameter_components(self) -> dict[str, Component]:
        """Return this library's visible global parameters by expanded name."""
        return {
            component.name: component
            for component in self._stylesheet.package.components.values()
            if component.kind == "variable"
            and component.name is not None
            and not component.hidden
            and component.signature is not None
            and component.signature.variable_kind == "param"
        }

    def _static_context(self, scope: HostScope) -> StaticContext:
        """The XSLT static context of *scope* under this host's profile.

        It combines the library's global variables and stylesheet functions
        with the scope's own declarations. The library spells a global by its
        expanded name, so any prefix the scope binds to its namespace reaches
        it; a scope variable of the same name replaces it, as a local variable
        shadows a global.
        """
        if not isinstance(scope, HostScope):
            raise TypeError("scope must be a HostScope")
        variables = dict(self._library.variables)
        variables.update(
            (name, StaticVariable(name=name, sequence_type=self._item_sequence))
            for name in scope.variable_names
        )
        return StaticContext(
            namespaces=scope.namespaces,
            base_uri=scope.base_uri if scope.base_uri is not None else self.base_uri,
            version=self.version,
            schema=self._library.schema,
            variables=variables,
            functions=self._library.functions,
            profile=self._stylesheet.profile,
        )


class _Library:
    """Builds the in-memory ``xsl:transform`` that carries a host's library."""

    def __init__(
        self,
        declarations: Sequence[XdmNode],
        version: str,
        namespaces: Mapping[str, str] | None = None,
        variables: Iterable[HostVariable] | None = None,
    ) -> None:
        self.document = XdmDocument(
            source_name=_LIBRARY_SOURCE,
            source_index=SourceIndex(_LIBRARY_SOURCE, b"<library/>"),
            document_uri=None,
            base_uri=None,
        )
        self._ids = count(1)
        # Only caller-supplied namespaces (plus the built-ins) are merged
        # into copied declarations below. Prefixes collected from other
        # declarations bind on the library root for the static context,
        # but they are not imported into an unrelated declaration's own
        # in-scope namespaces, where they could shadow its resolution.
        self._extra_in_scope = MappingProxyType(
            {
                "xml": XML_NS,
                "xsl": XSLT_NS,
                **{
                    prefix: uri
                    for prefix, uri in (namespaces or {}).items()
                    if prefix and prefix != "xml"
                },
            }
        )
        root = self._root(version, declarations, namespaces)
        for variable in variables or ():
            root._append_child(self._variable(variable, root))
        for declaration in declarations:
            root._append_child(self._copy(declaration, root))
        self.document._finalize_document_order()

    def _root(
        self,
        version: str,
        declarations: Sequence[XdmNode],
        extra_namespaces: Mapping[str, str] | None = None,
    ) -> XdmNode:
        """The library root, declaring every prefix the declarations had in scope.

        A hosted expression resolves a ``key()`` name with its own scope
        namespaces, so conflicting declaration prefixes stay distinguishable.
        The root still records the declarations' prefixes as the library's
        static bindings, which a context without a static namespace map uses.
        A default namespace is left out: it never reaches an XPath expression.
        """
        namespaces: dict[str, str] = {"xsl": XSLT_NS}
        for declaration in declarations:
            for prefix, uri in declaration.in_scope_namespaces.items():
                if prefix and prefix != "xml":
                    namespaces.setdefault(prefix, uri)
        for prefix, uri in (extra_namespaces or {}).items():
            if prefix and prefix != "xml":
                namespaces.setdefault(prefix, uri)
        in_scope = MappingProxyType({"xml": XML_NS, **namespaces})
        root = XdmNode(
            NodeKind.ELEMENT,
            document=self.document,
            node_id=next(self._ids),
            source_name=_LIBRARY_SOURCE,
            source_index=self.document.source_index,
            parent=self.document,
            name=_TRANSFORM,
            in_scope_namespaces=in_scope,
            namespace_declarations=tuple(namespaces.items()),
            prefix="xsl",
            namespace_uri=XSLT_NS,
        )
        self.document._append_child(root)
        self.document._root_element = root
        root._append_attribute(
            XdmNode(
                NodeKind.ATTRIBUTE,
                document=self.document,
                node_id=next(self._ids),
                source_name=_LIBRARY_SOURCE,
                source_index=self.document.source_index,
                parent=root,
                name="version",
                value=version,
                in_scope_namespaces=in_scope,
                annotations=_ATTRIBUTE_ANNOTATION,
            )
        )
        for prefix, uri in in_scope.items():
            root._append_namespace_node(
                XdmNode(
                    NodeKind.NAMESPACE,
                    document=self.document,
                    node_id=next(self._ids),
                    source_name=_LIBRARY_SOURCE,
                    source_index=self.document.source_index,
                    parent=root,
                    name=prefix,
                    value=uri,
                    in_scope_namespaces=in_scope,
                    prefix=prefix,
                )
            )
        return root

    def _variable(self, variable: HostVariable, root: XdmNode) -> XdmNode:
        """Build one library ``xsl:variable`` from a declaration's lexical context.

        The variable's own namespaces win over caller-supplied ones, and
        its type/base context ride along, so its ``select`` resolves as
        it did at its declaration site.
        """
        in_scope = MappingProxyType({**self._extra_in_scope, **variable.namespaces})
        element = XdmNode(
            NodeKind.ELEMENT,
            document=self.document,
            node_id=next(self._ids),
            source_name=_LIBRARY_SOURCE,
            source_index=self.document.source_index,
            parent=root,
            name=f"{{{XSLT_NS}}}variable",
            in_scope_namespaces=in_scope,
            base_uri=variable.base_uri,
            prefix="xsl",
            namespace_uri=XSLT_NS,
        )
        attributes = [("name", variable.name), ("select", variable.select)]
        if variable.as_type is not None:
            attributes.append(("as", variable.as_type))
        for attribute_name, attribute_value in attributes:
            element._append_attribute(
                XdmNode(
                    NodeKind.ATTRIBUTE,
                    document=self.document,
                    node_id=next(self._ids),
                    source_name=_LIBRARY_SOURCE,
                    source_index=self.document.source_index,
                    parent=element,
                    name=attribute_name,
                    value=attribute_value,
                    in_scope_namespaces=in_scope,
                    base_uri=variable.base_uri,
                    annotations=_ATTRIBUTE_ANNOTATION,
                )
            )
        return element

    def _copy(self, source: XdmNode, parent: XdmNode) -> XdmNode:
        """Copy one node into the library, keeping its provenance and bindings.

        Each node keeps the name, attributes, namespaces, base URI, and source
        position it has in its own document, as the whitespace filter's clone
        does for a source document. Only the tree it belongs to changes, and
        node identifiers are issued afresh because the library may gather
        declarations from several documents. Only caller-supplied
        namespaces are merged in for prefixes the source node did not
        have in scope, so a gathered declaration resolves its QNames
        against its own bindings first and the caller's second; prefixes
        collected from unrelated declarations never leak into it.
        """
        in_scope = MappingProxyType({**self._extra_in_scope, **source.in_scope_namespaces})
        copy = XdmNode(
            source.kind,
            document=self.document,
            node_id=next(self._ids),
            source_name=source._source_name,
            source_index=source._source_index,
            parent=parent,
            name=source.name,
            value=source._value,
            target=source.target,
            annotations=source.annotation,
            base_uri=source.base_uri,
            in_scope_namespaces=in_scope,
            namespace_declarations=source.namespace_declarations,
            path=source._path,
            prefix=source.prefix,
            namespace_uri=source.namespace_uri,
        )
        for attribute in source.attributes:
            copy._append_attribute(self._copy(attribute, copy))
        for namespace in source.namespace_nodes:
            copy._append_namespace_node(self._copy(namespace, copy))
        for child in source.children:
            copy._append_child(self._copy(child, copy))
        return copy


def _scope_locals(scope: HostScope) -> frozenset[str]:
    """The expanded names of *scope*'s variables.

    A scope variable is a local declaration, even when the library declares a
    global with the same expanded name. Keeping the expanded names on the
    handle lets a session tell the two apart at evaluation time.
    """
    if not scope.variable_names:
        return frozenset()
    static = XPathStaticContext(namespaces=scope.namespaces)
    return frozenset(_expanded_variable_name(name, static) for name in scope.variable_names)


def _is_static_parameter(component: Component) -> bool:
    """Whether *component* is an ``xsl:param`` fixed at compile time."""
    value = component.declaration.attribute("static")
    return value in ("yes", "true", "1")


def _is_implicitly_mandatory(component: Component, sequence_type: CompiledSequenceType) -> bool:
    """Whether an XSLT 3.0 ``xsl:param`` has no default and rejects the empty sequence.

    XSLT 3.0 section 9.2.2 makes such a parameter mandatory even without
    ``required="yes"``.  XSLT 2.0 defines no equivalent rule, so the caller
    consults this helper only under the 3.0 profile.  A declared sequence type
    that admits the empty sequence, or a select expression or sequence
    constructor that supplies a default, keeps the parameter optional.
    """
    if component.declaration.attribute("select") is not None or component.body.children:
        return False
    if sequence_type.item_type is None:
        return False
    return sequence_type.occurrence in ("", "+")


def _permitted(declarations: Sequence[object], version: str) -> tuple[XdmNode, ...]:
    """Return *declarations* once each is an XSLT element the library carries."""
    checked: list[XdmNode] = []
    for declaration in declarations:
        if (
            not isinstance(declaration, XdmNode)
            or declaration.kind is not NodeKind.ELEMENT
            or declaration.namespace_uri != XSLT_NS
        ):
            raise TypeError("declarations must be top-level XSLT declaration elements")
        local = declaration.local_name
        if local == "template" and version == "1.0":
            # A native 1.0 host has no stylesheet functions and no other hosted
            # entry into a template, so a compiled template is unreachable.
            raise XsltStaticError(
                "xsl:template is not reachable in a native XSLT 1.0 expression host",
                code=UNSUPPORTED_FEATURE_CODE,
                uri=declaration.document.document_uri,
                location=declaration.source_location(),
            )
        if local not in _LIBRARY_DECLARATIONS:
            raise XsltStaticError(
                f"xsl:{local} is not a declaration the expression host supports",
                code=UNSUPPORTED_FEATURE_CODE,
                uri=declaration.document.document_uri,
                location=declaration.source_location(),
            )
        checked.append(declaration)
    return tuple(checked)


def _compile_library(
    processor: XsltProcessor,
    declarations: Sequence[object],
    version: str,
    namespaces: Mapping[str, str] | None = None,
    variables: Iterable[HostVariable] | None = None,
) -> tuple[CompiledStylesheet, StaticContext]:
    """Compile *declarations* as the processor's principal library module.

    The module is built from the declarations' own nodes and handed to the
    loader already parsed, so nothing reads it through the resource policy.
    Its ``xsl:import`` and ``xsl:include`` references are ordinary module loads
    from there on, and the processor compiles the complete module and package
    closure. The returned static context is the library root's: the globals
    and stylesheet functions a declaration there can see.
    """
    checked = _permitted(declarations, version)
    loader = ModuleLoader(processor.resource_policy)
    module = loader._build_module(
        source_id=_LIBRARY_SOURCE,
        identity=None,
        document=_Library(checked, version, namespaces, variables).document,
    )
    effective = StaticPreprocessor().apply(module)
    stylesheet = processor.compile(effective)
    package = stylesheet.package
    root = normalize_element(effective.root, owner=package.name)
    library = _context_for(
        effective,
        root,
        package,
        stylesheet.schema_pool,
        stylesheet.profile,
        processor.default_collation,
        stylesheet.extensions,
        {},
    )
    return stylesheet, library


class _SessionResources(DocumentResources):
    """A session's document resolver: a held document is never read again.

    The invocation re-reads a held document through an application policy, so
    a document the session already holds would lose its identity and its
    budget exemption. Suppressing the policy for a held document leaves the
    rest of the ordinary resolution in place: a loaded URI keeps one
    package-filtered tree and is charged once, while a text resource of the
    same URI still needs authorization.

    The primary document is different. It is the tree its caller already
    holds, so it is returned exactly as supplied rather than filtered into a
    second tree that its own nodes could never match.

    The resolver also records each policy refusal it raises. A pattern
    predicate's every error is masked as a non-match, so without that record
    a policy refusing a document the predicate loads would silently become
    "the rule does not apply"; :meth:`XsltExpressionSession.matches` re-raises
    the recorded refusal outside the matcher.
    """

    #: Document URIs the caller supplied rather than the session loaded.
    _supplied: frozenset[str]

    #: The policy refusal raised by the latest unresolved read, if any.
    _refused: ResourcePolicyError | None

    @classmethod
    def over(
        cls, resources: DocumentResources, *, supplied: Sequence[str] = ()
    ) -> _SessionResources:
        """The resolver *resources* configures, sharing its document registry."""
        session = cls(
            resources.documents,
            policy=resources.policy,
            remote_policy=resources.remote_policy,
            collection_resolver=resources.collection_resolver,
            budget=resources.budget,
            schema_pool=resources.schema_pool,
            validation=resources.validation,
            validation_type=resources.validation_type,
            input_type_annotations=resources.input_type_annotations,
            space_rules=resources.space_rules,
            _xml_policy=resources._xml_policy,
            _xml_limits=resources._xml_limits,
        )
        session._supplied = frozenset(supplied)
        session._refused = None
        return session

    def _policy_for(self, target: str, *, label: str, held: bool = False) -> _DocumentPolicy | None:
        """Select the policy for *target*, or none for a document already held.

        A held document resolves without a read, as
        :meth:`DocumentResources.resolve` already provides. A text resource
        with the same URI is not a document: it keeps its own authorization.
        """
        if label == "document" and target in self.documents:
            return None
        return super()._policy_for(target, label=label, held=held)

    def resolve(
        self,
        uri: str,
        *,
        base: str | None,
        validation: str | None = None,
        type_name: str | None = None,
        schema_pool: object = _UNSET,
        input_type_annotations: str | object = _UNSET,
        package: str | None = None,
    ) -> XdmDocument:
        """Return the document identified by *uri*.

        A URI the caller supplied returns the supplied tree unchanged. Any
        other document resolves as :meth:`DocumentResources.resolve` resolves
        it, with a held document reused instead of read again.
        """
        target = resolve_document_uri(uri, base)
        if target in self._supplied:
            return self.documents[target]
        try:
            return super().resolve(
                uri,
                base=base,
                validation=validation,
                type_name=type_name,
                schema_pool=schema_pool,
                input_type_annotations=input_type_annotations,
                package=package,
            )
        except ResourcePolicyError as error:
            self._refused = error
            raise

    def read_bytes(self, uri: str, *, base: str | None) -> bytes:
        """Read one text resource, recording a policy refusal before re-raising it."""
        try:
            return super().read_bytes(uri, base=base)
        except ResourcePolicyError as error:
            self._refused = error
            raise


class XsltExpressionSession:
    """One validation's evaluation state.

    A session owns everything that must not cross validations: the supplied
    variable values, ``current()``, lazy indexes, per-document caches, global
    declaration values, loaded documents, the stable date and time, one
    pattern matcher per pattern, and one execution budget. It evaluates on a
    single thread; concurrent validations each open their own session.
    """

    __slots__ = ("_host", "_invocation", "_matchers", "_package_name", "_resources")

    def __init__(
        self,
        host: XsltExpressionHost,
        invocation: _Invocation,
        resources: _SessionResources,
    ) -> None:
        self._host = host
        self._invocation = invocation
        self._resources = resources
        self._package_name = invocation.package.name
        self._matchers: dict[HostedPattern, PatternMatcher] = {}

    def evaluate(
        self,
        expression: HostedExpression,
        *,
        context: XdmItem,
        variables: Mapping[str, XdmSequence] | None = None,
    ) -> XdmSequence:
        """Evaluate *expression* with *context* as its context item.

        ``current()`` is *context* for the whole evaluation, including inside
        nested predicates. ``variables`` holds the values of the variable
        names the expression's scope declared; a declared name with no value
        is a dynamic error, never the empty sequence and never a library
        global of the same name.

        A library global the expression references is evaluated before the
        expression runs, as for a pattern. An initializer that fails is then
        an error even where a lazier evaluation would never have used the
        value.

        A dynamic error propagates as an XSLT error. A coded failure raised by
        the XPath engine becomes :class:`~pyxsd.xslt.errors.XsltDynamicError`
        carrying that code and the original failure as its cause, as it would
        at the boundary of a transformation. An execution-budget alarm and an
        uncoded failure keep their own identity.
        """
        if not isinstance(expression, HostedExpression):
            raise TypeError("expression must be a HostedExpression")
        if expression.host is not self._host:
            raise ValueError("the expression was compiled by a different XsltExpressionHost")
        compiled = expression.compiled
        evaluation = EvaluationContext(
            focus=Focus.singleton(context),
            locals=dict(variables or {}),
            package_name=self._package_name,
            final_output=False,
        )
        try:
            self._bind_globals(compiled, evaluation.locals, expression.locals)
            return self._invocation._evaluate(compiled, evaluation)
        except XsltError:
            raise
        except Exception as error:
            if is_budget_alarm(error):
                raise
            wrapped = self._invocation.coded_boundary_error(error)
            if wrapped is None:
                raise
            raise wrapped from error

    def ebv(
        self,
        expression: HostedExpression,
        *,
        context: XdmItem,
        variables: Mapping[str, XdmSequence] | None = None,
    ) -> bool:
        """Return the effective boolean value of *expression* under XSLT rules.

        The empty sequence is false and a sequence whose first item is a node
        is true; a single boolean, string, or number follows its value. Any
        other sequence has no effective boolean value and raises
        :class:`~pyxsd.xslt.errors.XsltError` with code ``FORG0006``.
        """
        return _effective_boolean(self.evaluate(expression, context=context, variables=variables))

    def evaluate_template(
        self,
        template: HostedValueTemplate,
        *,
        context: XdmItem,
        variables: Mapping[str, XdmSequence] | None = None,
    ) -> str:
        """Evaluate one hosted value template with *context* as its context item.

        ``current()`` is *context* for every expression part, including inside
        nested predicates. ``variables`` and the handle's scope follow
        :meth:`evaluate`: a declared name with no value is an unbound-variable
        dynamic error, never the empty sequence and never a library global of
        the same name. Literal parts are returned unchanged; each expression
        part is converted to a string under the template's XSLT rules.

        A dynamic error propagates as an XSLT error through the same boundary
        :meth:`evaluate` uses.
        """
        if not isinstance(template, (HostedAttributeValueTemplate, HostedTextValueTemplate)):
            raise TypeError(
                "template must be a HostedAttributeValueTemplate or HostedTextValueTemplate"
            )
        if template.host is not self._host:
            raise ValueError("the template was compiled by a different XsltExpressionHost")
        evaluation = self._evaluation(context, variables)
        try:
            for expression in template.compiled.expressions:
                self._bind_globals(expression, evaluation.locals, template.locals)
            return self._invocation._value_template(template.compiled, evaluation)
        except XsltError:
            raise
        except Exception as error:
            if is_budget_alarm(error):
                raise
            wrapped = self._invocation.coded_boundary_error(error)
            if wrapped is None:
                raise
            raise wrapped from error

    def coerce(
        self,
        value: Any,
        sequence_type: HostedSequenceType,
        *,
        label: str = "value",
        code: str = "XTTE0570",
        strict: bool = False,
    ) -> XdmSequence:
        """Convert *value* to the sequence type *sequence_type*.

        The value is first converted to an XDM sequence by
        :func:`pyxsd.xdm.as_xdm` and then checked by the processor's own
        function-conversion rules, including atomization, casting, and
        cardinality. No Schematron or host code stringifies the value.

        *label* names the value in a failure message and *code* selects the
        XSLT error code, ``XTTE0570`` for a variable by default and
        ``XTTE0590`` for a parameter. *strict* selects the processor's
        function-conversion-only atomic path: an untyped value may be cast, but
        an already-typed string or boolean is not lexically cast into another
        type. A type or cardinality failure raises
        :class:`~pyxsd.xslt.errors.XsltError` with that code, carrying the
        handle's source location when one was supplied. The active language
        profile's XDM 2.0 item-kind check applies to the converted value, as it
        does to a bound variable or supplied parameter.
        """
        if not isinstance(sequence_type, HostedSequenceType):
            raise TypeError("sequence_type must be a HostedSequenceType")
        if sequence_type.host is not self._host:
            raise ValueError("the sequence type was compiled by a different XsltExpressionHost")
        try:
            coerced = self._invocation._coerce(
                as_xdm(value),
                sequence_type.compiled,
                code=code,
                label=label,
                package_name=self._package_name,
                strict=strict,
            )
        except XsltError as error:
            location = sequence_type.location
            if location is not None and error.location is None:
                error.location = location
                error.uri = error.uri or location.source
                error.module = error.module or location.source
            raise
        self._invocation.profile_for().check_xdm_2_0_value(coerced, label)
        return coerced

    def _evaluation(
        self,
        context: XdmItem,
        variables: Mapping[str, XdmSequence] | None,
    ) -> EvaluationContext:
        """The evaluation context one hosted expression or template starts from."""
        return EvaluationContext(
            focus=Focus.singleton(context),
            locals=dict(variables or {}),
            package_name=self._package_name,
            final_output=False,
        )

    def matches(
        self,
        pattern: HostedPattern,
        *,
        candidate: XdmNode,
        variables: Mapping[str, XdmSequence] | None = None,
    ) -> bool:
        """Return whether *pattern* matches *candidate*.

        Matching follows XSLT template-rule matching: ``current()`` inside a
        predicate is the candidate, and a dynamic error raised while matching
        is a non-match (XSLT 3.0 section 5.5.4). An execution-budget alarm is
        never masked and propagates.

        ``variables`` holds the values of the variable names the pattern's
        scope declared. A scope variable with no supplied value is not
        masked: it is a dynamic error (``XPST0008``) even when the library
        declares a global of the same name, as it is in :meth:`evaluate`. A
        name the scope did not declare is bound by the invocation when the
        library declares it (``current()``, or a global).

        A resource policy's refusal of a document or text resource the
        pattern loads is not a pattern failure either: it keeps its own
        :class:`~pyxsd.resource_policy.ResourcePolicyError` identity and
        propagates, as it does from :meth:`evaluate`.
        """
        if not isinstance(pattern, HostedPattern):
            raise TypeError("pattern must be a HostedPattern")
        if pattern.host is not self._host:
            raise ValueError("the pattern was compiled by a different XsltExpressionHost")
        if not isinstance(candidate, XdmNode):
            raise TypeError("the pattern candidate must be an XdmNode")
        compiled = pattern.compiled
        supplied = dict(variables) if variables else {}
        # XSLT masks a predicate's every error. An unbound variable would so
        # become a silent non-match, and the matcher binds ``current()``
        # itself. The invocation also binds the library's globals, by their
        # expanded names; a supplied scope variable is known by the name the
        # scope spells it with. A scope variable is never a global, so the
        # global of the same name does not exempt it.
        static = XPathStaticContext(namespaces=compiled.context.namespaces)
        supplied_names = {_expanded_variable_name(name, static) for name in supplied}
        unbound = sorted(
            name
            for name in compiled.variable_names
            if name != _CURRENT_VARIABLE
            and name not in supplied_names
            and (
                name in pattern.locals
                or self._invocation._global_component(self._package_name, name) is None
            )
        )
        if unbound:
            names = ", ".join(repr(name) for name in unbound)
            raise XsltDynamicError(
                f"the pattern references variables with no supplied value: {names}",
                code="XPST0008",
            )
        environment = self._invocation._pattern_environment_for(
            compiled,
            self._package_name,
            locals_=supplied or None,
            shadowed=pattern.locals,
        )
        # The matcher masks every error but an alarm. A policy refusal is not
        # a pattern failure, so the session's resolver records it and it is
        # re-raised here, outside the mask.
        self._resources._refused = None
        matched = self._matcher(pattern).matches(candidate, environment)
        refusal = self._resources._refused
        if refusal is not None:
            raise refusal
        return matched

    def take_step(self) -> None:
        """Charge one unit of host-language driver work to the execution budget.

        The ledger is the same one hosted expressions, pattern matches, and
        document loads use, so a host language that walks its own candidates
        can charge each visit here instead of leaving that work unbounded. An
        exhausted ``max_steps`` raises the standard uncatchable
        :class:`~pyxsd.xslt.errors.XsltDynamicError` with code
        ``PYXSD-XSLT-001``.
        """
        budget = self._invocation.budget
        if not budget.take_step():
            raise resource_error(budget.exhaustion("step", "max_steps", budget.steps + 1))

    def budget_exhaustion(self) -> tuple[str, int, int] | None:
        """The limit field this session's last refused charge belongs to.

        The value is ``(field, configured, observed)``, matching the runtime
        ledger's own accounting, or ``None`` when no charge was refused. A host
        language uses it to report a typed limit failure for an alarm the
        engine raised inside an expression or document load.
        """
        return self._invocation.budget.last_exhaustion

    def load_document(self, uri: str, *, base_uri: str | None = None) -> XdmDocument:
        """Return the document that *uri* identifies in this session.

        A relative *uri* is resolved against *base_uri*, or against the host's
        base URI when *base_uri* is ``None``; a relative reference with no
        base URI at all is the XSLT error ``XTDE1162``.

        The session's resource policy authorizes the read. Its denial keeps its
        own :class:`~pyxsd.resource_policy.ResourcePolicyError` and no other
        source is tried. Without a policy, a canonical local ``file`` URI is
        read from the filesystem and other URIs are unavailable
        (``FODC0002``).

        A document the session already holds is returned as it holds it, the
        supplied primary document included. Any other is loaded at most once
        and charged once to the document budget; the session then returns the
        same document for that URI, and ``doc()`` and ``document()`` select the
        same nodes.
        """
        return self._resources.resolve(
            uri,
            base=base_uri if base_uri is not None else self._host.base_uri,
            package=self._package_name,
        )

    def _bind_globals(
        self,
        compiled: CompiledExpression,
        supplied: Mapping[str, XdmSequence],
        shadowed: frozenset[str],
    ) -> None:
        """Bind the library globals *compiled* references before it runs.

        The invocation binds an unevaluated global on demand only under the
        lexical name its package spells the variable with, so an expression
        that uses another prefix for the same namespace would not find it. As
        a pattern's environment does, this evaluates the referenced globals
        first, and the invocation then binds each by its expanded name.

        *shadowed* holds the expanded names the scope declared. Those names
        are locals, so the global of the same name is never evaluated or
        substituted; a referenced shadowed name with no supplied value is a
        dynamic error.
        """
        supplied_names = {
            _expanded_variable_name(name, compiled.static_context) for name in supplied
        }
        missing = sorted((compiled.free_variable_names & shadowed) - supplied_names)
        if missing:
            names = ", ".join(repr(name) for name in missing)
            raise XsltDynamicError(
                f"the expression references variables with no supplied value: {names}",
                code="XPST0008",
            )
        for name in sorted(compiled.free_variable_names - supplied_names - shadowed):
            component = self._invocation._global_component(self._package_name, name)
            assert component is not None
            self._invocation._evaluate_global(component)

    def _matcher(self, pattern: HostedPattern) -> PatternMatcher:
        """This session's matcher for *pattern*, created on first use."""
        matcher = self._matchers.get(pattern)
        if matcher is None:
            matcher = PatternMatcher(pattern.compiled)
            self._matchers[pattern] = matcher
        return matcher
