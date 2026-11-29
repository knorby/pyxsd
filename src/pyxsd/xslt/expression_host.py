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
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, TypeAlias

from pyxsd.resource_policy import ResourcePolicy
from pyxsd.xdm import XdmItem, XdmSequence
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xpath.engine import CompiledExpression
from pyxsd.xpath.environment import Focus
from pyxsd.xslt.compiler.context import XSLT_NS, StaticContext, StaticVariable
from pyxsd.xslt.compiler.expressions import (
    CompiledSequenceType,
    compile_sequence_type,
    compile_xpath,
)
from pyxsd.xslt.compiler.pattern_syntax import _CURRENT_VARIABLE
from pyxsd.xslt.compiler.patterns import CompiledPattern, PatternMatcher, compile_pattern
from pyxsd.xslt.errors import XsltDynamicError, XsltError, is_budget_alarm
from pyxsd.xslt.processor import (
    _PROCESSOR_LANGUAGES,
    CompiledStylesheet,
    XsltProcessor,
    _Invocation,
    _InvocationOptions,
)
from pyxsd.xslt.runtime.context import EvaluationContext
from pyxsd.xslt.runtime.frames import ExecutionBudget, ExecutionLimits
from pyxsd.xslt.runtime.instructions import _effective_boolean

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

#: The in-memory module that carries a host's XSLT declarations.
_LIBRARY_MODULE = f'<xsl:transform xmlns:xsl="{XSLT_NS}" version="{{version}}"/>'


@dataclass(frozen=True, slots=True)
class HostScope:
    """The static context of one lexical position in a host document.

    ``namespaces`` are the namespace declarations in scope for the query,
    ``variable_names`` the variables it may reference, and ``base_uri`` the
    base URI for resolving relative document references. A ``None`` base URI
    inherits the host's. The built-in XSLT prefixes (``xs``, ``fn``, ``xsl``,
    ``xml``, and the rest) are in scope everywhere, as they are in a
    stylesheet.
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
    _item_sequence: CompiledSequenceType

    @classmethod
    def compile(
        cls,
        declarations: Sequence[XdmNode] = (),
        *,
        version: LanguageVersion,
        base_uri: str | None = None,
        resource_policy: ResourcePolicy | None = None,
    ) -> XsltExpressionHost:
        """Compile the XSLT library of a host and return its expression host.

        *version* selects the XSLT language profile (``"1.0"``, ``"2.0"``, or
        ``"3.0"``) and with it the XPath grammar, function surface, and
        compatibility rules of every expression and pattern. Any other value
        raises :class:`ValueError`.

        *declarations* are top-level ``xsl:*`` declaration elements. Compiling
        them is not implemented yet, so a non-empty *declarations* raises
        :class:`NotImplementedError` instead of being ignored.

        *base_uri* is the default base URI of every scope that names none.
        *resource_policy* authorizes the library module's own reads and, in a
        session that supplies no policy of its own, the documents that
        session loads. The library module reaches the policy as an in-memory
        byte stream, as every in-memory stylesheet module does.
        """
        if version not in _PROCESSOR_LANGUAGES:
            raise ValueError(f"unsupported XSLT version {version!r}")
        if declarations:
            raise NotImplementedError(
                "compiling XSLT declarations into the host library is not implemented yet"
            )
        # The library is an in-memory module. Its profile gives every hosted
        # expression the XSLT function surface of the selected version.
        processor = XsltProcessor(
            language=version,
            xpath=_PROCESSOR_LANGUAGES[version],
            resource_policy=resource_policy,
        )
        stylesheet = processor.compile(io.BytesIO(_LIBRARY_MODULE.format(version=version).encode()))
        return cls(
            version=version,
            base_uri=base_uri,
            _stylesheet=stylesheet,
            _item_sequence=compile_sequence_type(
                "item()*", StaticContext(version=version, profile=stylesheet.profile)
            ),
        )

    def expression(self, source: str, *, scope: HostScope) -> HostedExpression:
        """Compile the XPath *source* in *scope*.

        An empty or invalid expression, an unbound namespace prefix, or a
        reference to a variable outside ``scope.variable_names`` raises
        :class:`~pyxsd.xslt.errors.XsltStaticError`.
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
        declarations evaluate against. It is used as supplied and is never
        parsed or validated again; anything else raises :class:`TypeError`.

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
        return XsltExpressionSession(self, invocation)

    def _static_context(self, scope: HostScope) -> StaticContext:
        """The XSLT static context of *scope* under this host's profile."""
        if not isinstance(scope, HostScope):
            raise TypeError("scope must be a HostScope")
        variables = {
            name: StaticVariable(name=name, sequence_type=self._item_sequence)
            for name in scope.variable_names
        }
        return StaticContext(
            namespaces=scope.namespaces,
            base_uri=scope.base_uri if scope.base_uri is not None else self.base_uri,
            version=self.version,
            variables=variables,
            profile=self._stylesheet.profile,
        )


class XsltExpressionSession:
    """One validation's evaluation state.

    A session owns everything that must not cross validations: the supplied
    variable values, ``current()``, lazy indexes, per-document caches, global
    declaration values, loaded documents, the stable date and time, one
    pattern matcher per pattern, and one execution budget. It evaluates on a
    single thread; concurrent validations each open their own session.
    """

    __slots__ = ("_host", "_invocation", "_matchers")

    def __init__(self, host: XsltExpressionHost, invocation: _Invocation) -> None:
        self._host = host
        self._invocation = invocation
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
        is a dynamic error, never the empty sequence.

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
        evaluation = EvaluationContext(
            focus=Focus.singleton(context),
            locals=dict(variables or {}),
            final_output=False,
        )
        try:
            return self._invocation._evaluate(expression.compiled, evaluation)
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
        masked: it is a dynamic error (``XPST0008``), as it is in
        :meth:`evaluate`.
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
        # itself. Only the caller's variables count as bound: a global
        # declared in the host's XSLT library is bound by the invocation and
        # must join them once declarations are compiled.
        unbound = compiled.variable_names - supplied.keys() - {_CURRENT_VARIABLE}
        if unbound:
            names = ", ".join(repr(name) for name in sorted(unbound))
            raise XsltDynamicError(
                f"the pattern references variables with no supplied value: {names}",
                code="XPST0008",
            )
        environment = self._invocation._pattern_environment_for(
            compiled, None, locals_=supplied or None
        )
        return self._matcher(pattern).matches(candidate, environment)

    def _matcher(self, pattern: HostedPattern) -> PatternMatcher:
        """This session's matcher for *pattern*, created on first use."""
        matcher = self._matchers.get(pattern)
        if matcher is None:
            matcher = PatternMatcher(pattern.compiled)
            self._matchers[pattern] = matcher
        return matcher
