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
processor, so keys, stylesheet functions, global variables and parameters, and
decimal formats behave exactly as they do in a stylesheet. The module exists
only in memory and is never read through a resource policy; the modules it
imports or includes are ordinary loads that the policy governs, and the
packages it uses come from the host's package resolver.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import count
from types import MappingProxyType
from typing import Literal, TypeAlias

from pyxsd.namespaces import XML_NS, XSD_NS
from pyxsd.resource_policy import ResourcePolicy
from pyxsd.source_spans import SourceIndex
from pyxsd.xdm import XdmItem, XdmSequence
from pyxsd.xdm.nodes import NodeKind, XdmAnnotation, XdmDocument, XdmNode
from pyxsd.xpath.engine import CompiledExpression, _expanded_variable_name
from pyxsd.xpath.environment import Focus, XPathStaticContext
from pyxsd.xslt.compiler.context import XSLT_NS, StaticContext, StaticVariable
from pyxsd.xslt.compiler.expressions import (
    CompiledSequenceType,
    compile_sequence_type,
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
from pyxsd.xslt.runtime.context import EvaluationContext
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits
from pyxsd.xslt.runtime.instructions import _effective_boolean
from pyxsd.xslt.runtime.resources import (
    _UNSET,
    DocumentResources,
    _DocumentPolicy,
    resolve_document_uri,
)

__all__ = [
    "HostScope",
    "HostedExpression",
    "HostedPattern",
    "LanguageVersion",
    "XsltExpressionHost",
    "XsltExpressionSession",
]

#: The XSLT language profiles a host can select, each paired with the XPath
#: version the processor normatively binds to it.
LanguageVersion: TypeAlias = Literal["1.0", "2.0", "3.0"]

#: Source name of the library module, which exists only in memory.
_LIBRARY_SOURCE = "<library>"

#: Top-level XSLT declarations the library carries. Each is observable by a
#: hosted expression (a key, a function, a global, a decimal format) or
#: composes the library (``xsl:import``, ``xsl:include``, ``xsl:use-package``).
#: Anything else would only be compiled or ignored, because nothing evaluates
#: it, so the host rejects it instead.
_LIBRARY_DECLARATIONS = frozenset(
    {"decimal-format", "function", "import", "include", "key", "param", "use-package", "variable"}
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
    library global shadows it inside the scope.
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


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedExpression:
    """One XPath expression compiled by an :class:`XsltExpressionHost`.

    The handle is immutable and shareable, and is meaningful only to a session
    of the host that compiled it. Two handles never compare equal: identity is
    their only equality.
    """

    source: str
    compiled: CompiledExpression
    host: XsltExpressionHost

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class HostedPattern:
    """One XSLT pattern compiled by an :class:`XsltExpressionHost`.

    The handle is immutable and shareable like :class:`HostedExpression`, and
    is valid only with a session of its own host. Its compiled pattern holds
    no evaluation state; each session keeps its own matcher for it.
    """

    source: str
    compiled: CompiledPattern
    host: XsltExpressionHost

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.source!r})"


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
    ) -> XsltExpressionHost:
        """Compile the XSLT library of a host and return its expression host.

        *version* selects the XSLT language profile (``"1.0"``, ``"2.0"``, or
        ``"3.0"``) and with it the XPath grammar, function surface, and
        compatibility rules of every expression and pattern. Any other value
        raises :class:`ValueError`.

        *declarations* are top-level ``xsl:*`` declaration elements:
        ``xsl:key``, ``xsl:function``, ``xsl:variable``, ``xsl:param``,
        ``xsl:decimal-format``, and the declarations that compose the library
        (``xsl:import``, ``xsl:include``, ``xsl:use-package``). They are copied
        into one in-memory ``xsl:transform`` module that keeps their namespace
        bindings, base URIs, and source locations, and the processor compiles
        that module under *version*. A static error inside a declaration
        therefore reports the element's position in its own document, and a
        declaration the selected profile does not define (``xsl:function``
        under 1.0, for instance) fails as it fails in a stylesheet.

        The library root also binds every prefix the declarations had in
        scope. The processor resolves a ``key()`` name against the root's
        bindings, so a hosted expression spells a prefixed key name with a
        prefix the declarations bind to that namespace.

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
        """
        if version not in _PROCESSOR_LANGUAGES:
            raise ValueError(f"unsupported XSLT version {version!r}")
        processor = XsltProcessor(
            language=version,
            xpath=_PROCESSOR_LANGUAGES[version],
            resource_policy=resource_policy,
            resolver=resolver,
        )
        stylesheet, library = _compile_library(processor, declarations, version)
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
        """
        return HostedExpression(source, compile_xpath(source, self._static_context(scope)), self)

    def pattern(self, source: str, *, scope: HostScope) -> HostedPattern:
        """Compile the XSLT pattern *source* in *scope*.

        A static failure is reported as :meth:`expression` reports one.
        """
        return HostedPattern(source, compile_pattern(source, self._static_context(scope)), self)

    def session(
        self,
        primary: XdmDocument,
        *,
        resource_policy: ResourcePolicy | None = None,
        limits: ExecutionLimits | None = None,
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
        ``None`` keeps the host's policy.
        """
        if not isinstance(primary, XdmDocument):
            raise TypeError("the primary document must be an XdmDocument")
        stylesheet = self._stylesheet
        if resource_policy is not None:
            # One processor snapshot carries the session's policy, so every
            # resource decision the invocation makes reads it.
            stylesheet = replace(
                stylesheet,
                processor=replace(stylesheet.processor, resource_policy=resource_policy),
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
            parameters={},
            output_uri=None,
            delivery="raw",
            entry="function",
        )
        invocation = _Invocation(stylesheet, options, budget=ExecutionBudget(limits))
        uri = primary.document_uri
        if uri is not None:
            invocation.documents[uri] = primary
        # The invocation's resolver re-reads a held document whenever an
        # application policy exists. The supplied primary must stay the tree
        # the caller sees, so the session's resolver never reads it again.
        invocation.document_resources = _SessionResources.over(
            invocation.document_resources, supplied=() if uri is None else (uri,)
        )
        return XsltExpressionSession(self, invocation)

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
            variables=variables,
            functions=self._library.functions,
            profile=self._stylesheet.profile,
        )


class _Library:
    """Builds the in-memory ``xsl:transform`` that carries a host's library."""

    def __init__(self, declarations: Sequence[XdmNode], version: str) -> None:
        self.document = XdmDocument(
            source_name=_LIBRARY_SOURCE,
            source_index=SourceIndex(_LIBRARY_SOURCE, b"<library/>"),
            document_uri=None,
            base_uri=None,
        )
        self._ids = count(1)
        root = self._root(version, declarations)
        for declaration in declarations:
            root._append_child(self._copy(declaration, root))
        self.document._finalize_document_order()

    def _root(self, version: str, declarations: Sequence[XdmNode]) -> XdmNode:
        """The library root, declaring every prefix the declarations had in scope.

        The processor resolves a ``key()`` name against the root's namespace
        bindings, so the root must offer the prefixes the declarations use. A
        default namespace is left out: it never reaches an XPath expression.
        """
        namespaces: dict[str, str] = {"xsl": XSLT_NS}
        for declaration in declarations:
            for prefix, uri in declaration.in_scope_namespaces.items():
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

    def _copy(self, source: XdmNode, parent: XdmNode) -> XdmNode:
        """Copy one node into the library, keeping its provenance and bindings.

        Each node keeps the name, attributes, namespaces, base URI, and source
        position it has in its own document, as the whitespace filter's clone
        does for a source document. Only the tree it belongs to changes, and
        node identifiers are issued afresh because the library may gather
        declarations from several documents.
        """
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
            in_scope_namespaces=source.in_scope_namespaces,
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


def _permitted(declarations: Sequence[object]) -> tuple[XdmNode, ...]:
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
    processor: XsltProcessor, declarations: Sequence[object], version: str
) -> tuple[CompiledStylesheet, StaticContext]:
    """Compile *declarations* as the processor's principal library module.

    The module is built from the declarations' own nodes and handed to the
    loader already parsed, so nothing reads it through the resource policy.
    Its ``xsl:import`` and ``xsl:include`` references are ordinary module loads
    from there on, and the processor compiles the complete module and package
    closure. The returned static context is the library root's: the globals
    and stylesheet functions a declaration there can see.
    """
    checked = _permitted(declarations)
    loader = ModuleLoader(processor.resource_policy)
    module = loader._build_module(
        source_id=_LIBRARY_SOURCE, identity=None, document=_Library(checked, version).document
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
    """

    #: Document URIs the caller supplied rather than the session loaded.
    _supplied: frozenset[str]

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
        )
        session._supplied = frozenset(supplied)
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
        return super().resolve(
            uri,
            base=base,
            validation=validation,
            type_name=type_name,
            schema_pool=schema_pool,
            input_type_annotations=input_type_annotations,
            package=package,
        )


class XsltExpressionSession:
    """One validation's evaluation state.

    A session owns everything that must not cross validations: the supplied
    variable values, ``current()``, lazy indexes, per-document caches, global
    declaration values, loaded documents, the stable date and time, one
    pattern matcher per pattern, and one execution budget. It evaluates on a
    single thread; concurrent validations each open their own session.
    """

    __slots__ = ("_host", "_invocation", "_matchers", "_package_name")

    def __init__(self, host: XsltExpressionHost, invocation: _Invocation) -> None:
        self._host = host
        self._invocation = invocation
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
        is a dynamic error, never the empty sequence, unless the library
        declares a global of that name, which is then the value.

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
            self._bind_globals(compiled, evaluation.locals)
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
        scope declared. A referenced variable with no supplied value is not
        masked: unless the invocation binds it (``current()``, or a global
        the library declares), it is a dynamic error (``XPST0008``), as it is
        in :meth:`evaluate`.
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
        # scope spells it with.
        static = XPathStaticContext(namespaces=compiled.context.namespaces)
        supplied_names = {_expanded_variable_name(name, static) for name in supplied}
        unbound = sorted(
            name
            for name in compiled.variable_names
            if name != _CURRENT_VARIABLE
            and name not in supplied_names
            and self._invocation._global_component(self._package_name, name) is None
        )
        if unbound:
            names = ", ".join(repr(name) for name in unbound)
            raise XsltDynamicError(
                f"the pattern references variables with no supplied value: {names}",
                code="XPST0008",
            )
        environment = self._invocation._pattern_environment_for(
            compiled, self._package_name, locals_=supplied or None
        )
        return self._matcher(pattern).matches(candidate, environment)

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
        resources = self._invocation.document_resources
        return resources.resolve(
            uri,
            base=base_uri if base_uri is not None else self._host.base_uri,
            package=self._package_name,
        )

    def _bind_globals(
        self, compiled: CompiledExpression, supplied: Mapping[str, XdmSequence]
    ) -> None:
        """Evaluate the library globals *compiled* references before it runs.

        The invocation binds an unevaluated global on demand only under the
        lexical name its package spells the variable with, so an expression
        that uses another prefix for the same namespace would not find it. As
        a pattern's environment does, this evaluates the referenced globals
        first, and the invocation then binds each by its expanded name. A
        supplied scope variable shadows the global of the same name and leaves
        that global unevaluated.
        """
        supplied_names = {
            _expanded_variable_name(name, compiled.static_context) for name in supplied
        }
        for name in sorted(compiled.free_variable_names - supplied_names):
            component = self._invocation._global_component(self._package_name, name)
            if component is not None:
                self._invocation._evaluate_global(component)

    def _matcher(self, pattern: HostedPattern) -> PatternMatcher:
        """This session's matcher for *pattern*, created on first use."""
        matcher = self._matchers.get(pattern)
        if matcher is None:
            matcher = PatternMatcher(pattern.compiled)
            self._matchers[pattern] = matcher
        return matcher
