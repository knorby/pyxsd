"""The XSLT expression host: XSLT evaluation without a transformation.

A native validator that is not a stylesheet (Schematron is the first) still
needs the processor's static contexts, pattern matching, context functions,
document resources, and execution budget.  These tests pin that seam: host
namespaces and variables reaching compiled expressions and patterns,
``current()`` surviving nested predicates, XSLT effective-boolean-value and
pattern error-masking rules, error identity at the session boundary, and
mutable state that never crosses a session.

The host also compiles a library of top-level XSLT declarations.  Keys,
stylesheet functions, global variables and parameters, and decimal formats
must reach hosted expressions and patterns through the processor's own
machinery, while the synthetic library module itself never needs a resource
policy's authorization and every real module or document still does.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import FrozenInstanceError
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from elementpath.exceptions import ElementPathZeroDivisionError
from tests.xslt.support import element_children, run_workers

from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm import XdmAtomic, XdmMap, XdmSequence
from pyxsd.xdm.nodes import NodeKind, XdmDocument, XdmNode
from pyxsd.xpath.engine import XPathEngine
from pyxsd.xslt.compiler.packages import PackageResolver
from pyxsd.xslt.errors import (
    IMPLEMENTATION_BUDGET_CODE,
    UNSUPPORTED_FEATURE_CODE,
    XsltDynamicError,
    XsltError,
    XsltStaticError,
)
from pyxsd.xslt.expression_host import (
    HostedAttributeValueTemplate,
    HostedExpression,
    HostedNodeBuilder,
    HostedPattern,
    HostedSequenceType,
    HostedTextValueTemplate,
    HostScope,
    HostVariable,
    XsltExpressionHost,
    expand_parameter_name,
)
from pyxsd.xslt.runtime.frames import ExecutionLimits

XSLT = "http://www.w3.org/1999/XSL/Transform"
XSD = "http://www.w3.org/2001/XMLSchema"
SCHEMATRON = "http://purl.oclc.org/dsdl/schematron"
CATALOGUE = "urn:catalogue"
CATALOGUE_DOCUMENT = b"""
<list xmlns:p="urn:catalogue">
  <p:item id="a">first</p:item>
  <p:item id="b">second</p:item>
</list>
"""
CODE_DOCUMENT = b'<list><item code="1">a</item><item code="2">b</item></list>'
LOOKUP = "urn:lookup"
XML = "http://www.w3.org/XML/1998/namespace"
MATH = "urn:math"
PRICE = "urn:price"
PRIMARY = "urn:instance:primary"

# Standalone XSLT declarations, each parsed from its own small document.
FUNCTION = f"""<xsl:function xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}"
    name="f:double" as="xs:integer">
  <xsl:param name="n" as="xs:integer"/>
  <xsl:sequence select="$n * 2"/>
</xsl:function>""".encode()
KEY = f'<xsl:key xmlns:xsl="{XSLT}" name="code" match="item" use="@code"/>'.encode()
#: A key whose index is built through a stylesheet function.
KEYED_BY_FUNCTION = (
    f'<xsl:key xmlns:xsl="{XSLT}" xmlns:f="{MATH}" name="code" match="item" use="f:double(@code)"/>'
).encode()
#: A prefixed key that also carries a default namespace, as a declaration
#: inside a host-language document does.
PRICED_KEY = (
    f'<xsl:key xmlns="{SCHEMATRON}" xmlns:xsl="{XSLT}" xmlns:p="{PRICE}" '
    'name="p:code" match="item" use="@code"/>'
).encode()
FORMAT = (
    f'<xsl:decimal-format xmlns:xsl="{XSLT}" xmlns:p="{PRICE}" name="p:money" '
    'decimal-separator="," grouping-separator="."/>'
).encode()
#: The same picture characters for the unnamed default decimal format.
DEFAULT_FORMAT = (
    f'<xsl:decimal-format xmlns:xsl="{XSLT}" decimal-separator="," grouping-separator="."/>'
).encode()
RATE = f'<xsl:variable xmlns:xsl="{XSLT}" xmlns:p="{PRICE}" name="p:rate" select="1.5"/>'.encode()
SCALE = f'<xsl:param xmlns:xsl="{XSLT}" name="scale" select="1000"/>'.encode()
ITEMS = f'<xsl:variable xmlns:xsl="{XSLT}" name="items" select="count(//item)"/>'.encode()
TRIPLED = f"""<xsl:function xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}"
    name="f:triple" as="xs:integer">
  <xsl:param name="n" as="xs:integer"/>
  <xsl:sequence select="$n * 3"/>
</xsl:function>""".encode()
PACKAGE = f"""<xsl:package xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}"
    name="urn:math:package" package-version="1.0" version="3.0">
  {TRIPLED.decode()}
  <xsl:expose component="function" names="f:triple" visibility="public"/>
</xsl:package>""".encode()
TEMPLATE = f'<xsl:template xmlns:xsl="{XSLT}" match="/"><out/></xsl:template>'.encode()
ACCUMULATOR = f"""<xsl:accumulator xmlns:xsl="{XSLT}" xmlns:a="{MATH}" xmlns:xs="{XSD}"
    name="a:count" as="xs:integer" initial-value="0">
  <xsl:accumulator-rule match="item" select="$value + 1"/>
</xsl:accumulator>""".encode()
INLINE_SCHEMA = f"""<xsl:import-schema xmlns:xsl="{XSLT}" xmlns:xs="{XSD}">
  <xs:schema><xs:element name="amount" type="xs:decimal"/></xs:schema>
</xsl:import-schema>""".encode()
TYPED_SCHEMA = f"""<xsl:import-schema xmlns:xsl="{XSLT}" xmlns:xs="{XSD}">
  <xs:schema targetNamespace="urn:types" xmlns:t="urn:types">
    <xs:simpleType name="code">
      <xs:restriction base="xs:string"><xs:pattern value="[A-Z]{{3}}"/></xs:restriction>
    </xs:simpleType>
    <xs:element name="amount" type="t:code"/>
  </xs:schema>
</xsl:import-schema>""".encode()
CALLS_NAMED_TEMPLATE = f"""<xsl:function xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}"
    name="f:from-named" as="xs:string">
  <xsl:call-template name="named"/>
</xsl:function>""".encode()
NAMED_TEMPLATE = f'<xsl:template xmlns:xsl="{XSLT}" name="named">from-named</xsl:template>'.encode()
CALLS_MATCH_TEMPLATE = f"""<xsl:function xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}"
    name="f:from-match" as="xs:string">
  <xsl:param name="node"/>
  <xsl:apply-templates select="$node"/>
</xsl:function>""".encode()
MATCH_TEMPLATE = f'<xsl:template xmlns:xsl="{XSLT}" match="item">from-match</xsl:template>'.encode()
PARAMETER = f'<xsl:param xmlns:xsl="{XSLT}" name="scale" select="1000"/>'.encode()
REQUIRED_PARAMETER = f'<xsl:param xmlns:xsl="{XSLT}" name="scale" required="yes"/>'.encode()
TYPED_PARAMETER = (
    f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="count" as="xs:integer+"/>'.encode()
)
STATIC_PARAMETER = f'<xsl:param xmlns:xsl="{XSLT}" name="scale" static="yes" select="1"/>'.encode()
PRICED_PARAMETER = (
    f'<xsl:param xmlns:xsl="{XSLT}" xmlns:p="{PRICE}" name="p:rate" select="2"/>'.encode()
)


def _document(xml: bytes = CODE_DOCUMENT) -> XdmDocument:
    return XdmDocument.parse(xml)


def _items(document: XdmDocument) -> tuple[XdmNode, XdmNode]:
    first, second = element_children(document.root_element)
    return first, second


def _first_item(document: XdmDocument) -> XdmNode:
    return element_children(document.root_element)[0]


def _declaration(xml: bytes, **parse: Any) -> XdmNode:
    """The root element of one standalone XSLT declaration."""
    return XdmDocument.parse(xml, **parse).root_element


def _foreign(document: XdmDocument) -> tuple[XdmNode, ...]:
    """The top-level XSLT elements of a host-language document."""
    return tuple(
        child
        for child in document.root_element.children
        if child.kind is NodeKind.ELEMENT and child.namespace_uri == XSLT
    )


def _raise(error: BaseException) -> Callable[..., Any]:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    return fail


class _MemoryPolicy:
    """A resource policy that serves fixed documents and records every read.

    Named documents are served from *documents* with the purpose the engine
    asks for, or refused with *error* when one is configured.
    """

    def __init__(
        self,
        documents: Mapping[str, bytes] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.documents = dict(documents or {})
        self.error = error
        self.reads: list[tuple[object, str | None, str]] = []

    def read(self, source: object, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        if self.error is not None:
            raise self.error
        if source not in self.documents:
            raise ResourcePolicyError(f"{source} is not an available document")
        return ResourceData(str(source), self.documents[str(source)])

    def parse(self, data: ResourceData, context: object) -> None:
        raise AssertionError("the XSLT engine consumes policy bytes without parse()")

    def purposes(self) -> list[str]:
        return [purpose for _, _, purpose in self.reads]


# ---------------------------------------------------------------------------
# The five base host behaviors


def test_expression_uses_supplied_namespaces_and_variables() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope(namespaces={"p": CATALOGUE}, variable_names=frozenset({"wanted"}))
    expression = host.expression("p:item[@id = $wanted]/string()", scope=scope)
    document = _document(CATALOGUE_DOCUMENT)
    root = document.root_element
    session = host.session(document)
    # The scope's declarations reach the static context: the variable is
    # visible and typed item()*, and the prefix is bound only when declared.
    static = expression.compiled.static_context
    assert static.variable_types == {"wanted": "item()*"}
    assert static.namespaces["p"] == CATALOGUE
    assert "p" not in HostScope().namespaces

    for wanted, text in (("a", "first"), ("b", "second")):
        value = (XdmAtomic.string(wanted),)
        # The list element is the context item, so p:item selects its children.
        result = session.evaluate(expression, context=root, variables={"wanted": value})
        assert result == (XdmAtomic.string(text),)

    # A node-valued variable keeps XDM node identity.
    (_, second) = element_children(root)
    (identifier,) = second.attributes
    selected = session.evaluate(
        host.expression("$wanted/@id", scope=scope), context=root, variables={"wanted": (second,)}
    )
    assert selected[0] is identifier


@pytest.mark.parametrize("version", ["1.0", "2.0", "3.0"])
def test_current_survives_nested_predicates(version: str) -> None:
    host = XsltExpressionHost.compile(version=version)  # type: ignore[arg-type]
    expression = host.expression("//item[@code = current()/@code]", scope=HostScope())
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    first_result = session.evaluate(expression, context=first)
    second_result = session.evaluate(expression, context=second)

    # One matching item for each context item, and each run selects the node
    # that was current for that run rather than the other one.
    assert len(first_result) == 1
    assert len(second_result) == 1
    assert first_result[0] is first
    assert second_result[0] is second
    assert first_result[0] is not second_result[0]


def test_ebv_uses_xslt_rules() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)
    root = document.root_element

    empty = session.ebv(host.expression("()", scope=HostScope()), context=root)
    nodes = session.ebv(host.expression("//item", scope=HostScope()), context=root)

    assert empty is False
    assert nodes is True


@pytest.mark.parametrize("version", ["1.0", "2.0", "3.0"])
def test_patterns_match_root_and_attribute(version: str) -> None:
    host = XsltExpressionHost.compile(version=version)  # type: ignore[arg-type]
    root_pattern = host.pattern("/", scope=HostScope())
    attribute_pattern = host.pattern("@code", scope=HostScope())
    document = _document(b'<list id="l"><item code="1" other="x">a</item></list>')
    session = host.session(document)
    root = document.root_element
    (item,) = element_children(root)
    code, other = item.attributes

    assert session.matches(root_pattern, candidate=document) is True
    assert session.matches(attribute_pattern, candidate=code) is True
    for nonroot in (root, item, code, other):
        assert session.matches(root_pattern, candidate=nonroot) is False
    for nonattribute in (document, root, item, other):
        assert session.matches(attribute_pattern, candidate=nonattribute) is False


def test_pattern_matchers_are_session_local() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope(namespaces={"p": CATALOGUE}, variable_names=frozenset({"wanted"}))
    pattern = host.pattern("p:item[@id = $wanted]", scope=scope)
    document = _document(CATALOGUE_DOCUMENT)
    first, second = _items(document)
    first_session = host.session(document)
    second_session = host.session(document)
    values = {name: {"wanted": (XdmAtomic.string(name),)} for name in ("a", "b")}

    assert first_session.matches(pattern, candidate=first, variables=values["a"]) is True
    assert first_session.matches(pattern, candidate=second, variables=values["a"]) is False
    assert second_session.matches(pattern, candidate=first, variables=values["b"]) is False
    assert second_session.matches(pattern, candidate=second, variables=values["b"]) is True

    # One compiled pattern is shared; the matchers and their caches are not.
    first_matcher = first_session._matcher(pattern)
    second_matcher = second_session._matcher(pattern)
    assert first_session._matcher(pattern) is first_matcher
    assert first_matcher is not second_matcher
    assert first_matcher.pattern is second_matcher.pattern is pattern.compiled


# ---------------------------------------------------------------------------
# Static context: language profile, scope, and handles


@pytest.mark.parametrize(("version", "xpath"), [("1.0", "1.0"), ("2.0", "2.0"), ("3.0", "3.1")])
def test_host_compiles_under_its_xslt_language_profile(version: str, xpath: str) -> None:
    host = XsltExpressionHost.compile(version=version)  # type: ignore[arg-type]
    document = _document()
    first, second = _items(document)
    session = host.session(document)
    expression = host.expression("//item[2]", scope=HostScope())
    pattern = host.pattern("item[2]", scope=HostScope())

    assert host.version == version
    assert expression.compiled.version == xpath
    assert pattern.compiled.context.xpath_version == xpath
    assert session.evaluate(expression, context=first) == (second,)
    assert session.matches(pattern, candidate=second) is True
    assert session.matches(pattern, candidate=first) is False


def test_xslt_1_0_host_rejects_xpath_2_syntax() -> None:
    host = XsltExpressionHost.compile(version="1.0")
    scope = HostScope()

    with pytest.raises(XsltStaticError, match=r"XPST0017"):
        host.expression("item/string()", scope=scope)
    later = XsltExpressionHost.compile(version="2.0").expression("item/string()", scope=scope)
    assert later.compiled.version == "2.0"


def test_compile_rejects_an_unsupported_version() -> None:
    with pytest.raises(ValueError, match=r"unsupported XSLT version '4\.0'"):
        XsltExpressionHost.compile(version="4.0")  # type: ignore[arg-type]


def test_unbound_prefixes_and_undeclared_variables_are_static_errors() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope(namespaces={"p": CATALOGUE})

    for compile_handle in (host.expression, host.pattern):
        with pytest.raises(XsltStaticError, match=r"XPST0081"):
            compile_handle("q:item", scope=scope)
    with pytest.raises(XsltStaticError, match=r"XPST0008"):
        host.expression("$wanted", scope=scope)
    with pytest.raises(XsltStaticError, match=r"XPST0008"):
        host.pattern("item[$wanted]", scope=scope)
    with pytest.raises(TypeError, match="HostScope"):
        host.expression("1", scope="item")  # type: ignore[arg-type]


def test_declared_variable_without_a_value_is_a_dynamic_error() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    expression = host.expression("$wanted", scope=HostScope(variable_names={"wanted"}))
    document = _document()

    with pytest.raises(XsltDynamicError) as caught:
        host.session(document).evaluate(expression, context=document.root_element)

    assert caught.value.code == "XPST0008"


def test_scope_base_uri_defaults_to_the_host_and_is_overridden_per_scope() -> None:
    document = _document()
    scope = HostScope(base_uri="http://example.org/include/")

    def base_uri(host: XsltExpressionHost, scope: HostScope) -> XdmSequence:
        expression = host.expression("static-base-uri()", scope=scope)
        return host.session(document).evaluate(expression, context=document)

    host = XsltExpressionHost.compile(version="3.0", base_uri="http://example.org/schema/")
    assert base_uri(host, HostScope()) == (XdmAtomic.any_uri("http://example.org/schema/"),)
    assert base_uri(host, scope) == (XdmAtomic.any_uri("http://example.org/include/"),)
    # A host without a base URI gives its scopes none either.
    assert base_uri(XsltExpressionHost.compile(version="3.0"), HostScope()) == ()
    assert base_uri(XsltExpressionHost.compile(version="3.0"), scope) == (
        XdmAtomic.any_uri("http://example.org/include/"),
    )


def test_scope_is_an_immutable_snapshot_of_its_inputs() -> None:
    namespaces = {"p": CATALOGUE}
    names = {"wanted"}
    scope = HostScope(namespaces=namespaces, variable_names=frozenset(names), base_uri=None)
    later = HostScope(variable_names=names)
    namespaces["p"] = "urn:replaced"
    names.add("other")

    assert scope.namespaces == {"p": CATALOGUE}
    assert scope.variable_names == frozenset({"wanted"})
    assert later.variable_names == frozenset({"wanted"})
    with pytest.raises(TypeError):
        scope.namespaces["q"] = "urn:q"  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        scope.base_uri = "http://example.org/"  # type: ignore[misc]


def test_scope_rejects_malformed_namespaces_and_variable_names() -> None:
    with pytest.raises(TypeError, match="namespaces must be a mapping"):
        HostScope(namespaces=[("p", CATALOGUE)])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="names must be a collection"):
        HostScope(variable_names="wanted")  # type: ignore[arg-type]


def test_handles_are_immutable_and_bound_to_their_host() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    other = XsltExpressionHost.compile(version="3.0")
    expression = host.expression("1", scope=HostScope())
    pattern = host.pattern("item", scope=HostScope())
    document = _document()
    session = host.session(document)

    assert isinstance(expression, HostedExpression)
    assert isinstance(pattern, HostedPattern)
    assert repr(expression) == "HostedExpression('1')"
    assert repr(pattern) == "HostedPattern('item')"
    with pytest.raises(FrozenInstanceError):
        expression.source = "2"  # type: ignore[misc]

    foreign_expression = other.expression("1", scope=HostScope())
    for evaluate in (session.evaluate, session.ebv):
        with pytest.raises(ValueError, match="different XsltExpressionHost"):
            evaluate(foreign_expression, context=document)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="different XsltExpressionHost"):
        session.matches(other.pattern("item", scope=HostScope()), candidate=document)
    with pytest.raises(TypeError, match="must be a HostedExpression"):
        session.evaluate(pattern, context=document)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be a HostedPattern"):
        session.matches(expression, candidate=document)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="candidate must be an XdmNode"):
        session.matches(pattern, candidate=XdmAtomic.integer(1))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Session: effective boolean value, error boundary, resources, limits


def test_ebv_follows_the_xslt_1_0_string_and_number_rules() -> None:
    host = XsltExpressionHost.compile(version="1.0")
    document = _document()
    session = host.session(document)
    root = document.root_element

    def ebv(source: str) -> bool:
        return session.ebv(host.expression(source, scope=HostScope()), context=root)

    assert ebv("'false'") is True
    assert ebv("''") is False
    assert ebv("0") is False
    assert ebv("count(//item)") is True
    assert ebv("//item[false()]") is False


def test_ebv_without_a_defined_value_is_a_type_error() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)

    with pytest.raises(XsltError, match=r"\[FORG0006\]"):
        session.ebv(host.expression("(1, 2)", scope=HostScope()), context=document)


def test_coded_engine_failures_become_xslt_dynamic_errors() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)

    with pytest.raises(XsltDynamicError) as caught:
        session.evaluate(host.expression("1 div 0", scope=HostScope()), context=document)

    assert caught.value.code == "FOAR0001"
    assert isinstance(caught.value.__cause__, ElementPathZeroDivisionError)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(XsltDynamicError("named failure", code="XTDE0001"), id="xslt-error"),
        pytest.param(RuntimeError("uncoded defect"), id="uncoded"),
        pytest.param(TimeoutError("the case exceeded its FOAR0001 budget"), id="alarm"),
    ],
)
def test_unconverted_failures_keep_their_identity(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    expression = host.expression("1 + 1", scope=HostScope())
    monkeypatch.setattr(XPathEngine, "evaluate", _raise(failure))

    with pytest.raises(type(failure)) as caught:
        host.session(document).evaluate(expression, context=document)

    assert caught.value is failure
    assert caught.value.__cause__ is None


def test_pattern_predicate_errors_are_non_matches() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    failing = host.pattern("item[1 div 0]", scope=HostScope())
    document = _document()
    first, _ = _items(document)
    session = host.session(document)

    assert session.matches(failing, candidate=first) is False
    # Outside a pattern the same failure is an operational error.
    with pytest.raises(XsltDynamicError, match=r"\[FOAR0001\]"):
        session.evaluate(host.expression("1 div 0", scope=HostScope()), context=first)


def test_pattern_referencing_an_unsupplied_variable_is_an_error() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope(variable_names={"wanted"})
    pattern = host.pattern("item[@code = $wanted]", scope=scope)
    document = _document()
    first, _ = _items(document)
    session = host.session(document)

    for variables in (None, {}):
        with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
            session.matches(pattern, candidate=first, variables=variables)
    supplied = {"wanted": (XdmAtomic.string("1"),)}
    assert session.matches(pattern, candidate=first, variables=supplied) is True
    # ``current()`` in a predicate is the candidate; the matcher binds it, so
    # it is not a variable the caller owes.
    positional = host.pattern("item[@code = current()/@code]", scope=HostScope())
    assert session.matches(positional, candidate=first) is True


def test_pattern_budget_alarm_is_not_masked() -> None:
    policy = _MemoryPolicy({"urn:first": b"<first/>", "urn:second": b"<second/>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    pattern = host.pattern("item[doc('urn:first') and doc('urn:second')]", scope=HostScope())
    document = _document()
    first, _ = _items(document)
    session = host.session(document, limits=ExecutionLimits(max_documents=1))

    with pytest.raises(XsltDynamicError) as caught:
        session.matches(pattern, candidate=first)

    assert caught.value.code == IMPLEMENTATION_BUDGET_CODE


def test_pattern_policy_denial_is_not_masked() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    pattern = host.pattern(f"item[doc('{LOOKUP}')]", scope=HostScope())
    document = _document()
    first, second = _items(document)
    denying = _MemoryPolicy()
    session = host.session(document, resource_policy=denying)

    # A refusal of the document the predicate loads keeps its own identity
    # instead of becoming a non-match that silently skips the rule.
    with pytest.raises(ResourcePolicyError, match="not an available document"):
        session.matches(pattern, candidate=first)
    assert [source for source, _, _ in denying.reads] == [LOOKUP]

    # An ordinary dynamic error in a predicate is still a non-match.
    assert (
        session.matches(host.pattern("item[1 div 0]", scope=HostScope()), candidate=second) is False
    )


class _RefuseOncePolicy:
    """Refuse the first read and serve every later one."""

    def __init__(self, content: bytes) -> None:
        self.content = content
        self.reads = 0

    def read(self, source: object, *, base: str | None, purpose: str) -> ResourceData:
        self.reads += 1
        if self.reads == 1:
            raise ResourcePolicyError(f"{source} is not an available text resource")
        return ResourceData(str(source), self.content)

    def parse(self, data: ResourceData, context: object) -> None:
        raise AssertionError("the XSLT engine consumes policy bytes without parse()")


def test_pattern_text_denial_is_raised_once_per_match() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    pattern = host.pattern("item[unparsed-text('urn:text') = 'x']", scope=HostScope())
    document = _document()
    first, second = _items(document)
    policy = _RefuseOncePolicy(b"x")
    session = host.session(document, resource_policy=policy)

    # The refusal of the text resource escapes the mask exactly as a refused
    # document does.
    with pytest.raises(ResourcePolicyError, match="text resource"):
        session.matches(pattern, candidate=first)

    # The record is not sticky: the next match asks the policy again, and the
    # served text lets the predicate decide.
    assert policy.reads == 1
    assert session.matches(pattern, candidate=second) is True
    assert policy.reads == 2


def test_session_opens_one_invocation_over_the_primary_document() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)

    assert session._invocation.options.global_context_item is document
    assert host.session(document)._invocation is not session._invocation
    with pytest.raises(TypeError, match="primary document must be an XdmDocument"):
        host.session(document.root_element)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="limits must be an ExecutionLimits value"):
        host.session(document, limits=10)  # type: ignore[arg-type]


def test_document_reads_need_a_policy() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())

    with pytest.raises(XsltDynamicError, match=r"\[FODC0002\]"):
        host.session(document).evaluate(expression, context=document)


def test_host_policy_governs_sessions_that_supply_none() -> None:
    policy = _MemoryPolicy({LOOKUP: b"<lookup>host</lookup>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())

    result = host.session(document).evaluate(expression, context=document)

    assert result[0].string_value == "host"
    # The policy sees the document read.  The host's own library module is
    # in memory and never asks for authorization.
    assert policy.purposes() == ["instance"]
    assert host.session(document).load_document(LOOKUP) is not None
    assert policy.purposes() == ["instance", "instance"]


def test_session_policy_replaces_the_host_policy() -> None:
    host_policy = _MemoryPolicy({LOOKUP: b"<lookup>host</lookup>"})
    session_policy = _MemoryPolicy({LOOKUP: b"<lookup>session</lookup>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=host_policy)
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())
    session = host.session(document, resource_policy=session_policy)

    assert session.evaluate(expression, context=document)[0].string_value == "session"
    assert host_policy.reads == []
    assert session_policy.purposes() == ["instance"]


def test_session_policy_denial_is_never_recovered() -> None:
    host = XsltExpressionHost.compile(
        version="3.0", resource_policy=_MemoryPolicy({LOOKUP: b"<lookup>host</lookup>"})
    )
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())
    denying = _MemoryPolicy()
    session = host.session(document, resource_policy=denying)

    with pytest.raises(ResourcePolicyError, match="not an available document"):
        session.evaluate(expression, context=document)

    assert [source for source, _, _ in denying.reads] == [LOOKUP]


def test_resource_alarm_passes_through_unchanged() -> None:
    alarm = TimeoutError("the case exceeded its budget")
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())
    session = host.session(document, resource_policy=_MemoryPolicy(error=alarm))

    with pytest.raises(TimeoutError) as caught:
        session.evaluate(expression, context=document)

    assert caught.value is alarm


def test_session_limits_bound_one_shared_execution_budget() -> None:
    policy = _MemoryPolicy({"urn:first": b"<first/>", "urn:second": b"<second/>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    document = _document()
    first = host.expression("doc('urn:first')/*/name()", scope=HostScope())
    second = host.expression("doc('urn:second')/*/name()", scope=HostScope())
    session = host.session(document, limits=ExecutionLimits(max_documents=1))

    assert session.evaluate(first, context=document)[0].string_value == "first"
    with pytest.raises(XsltDynamicError) as caught:
        session.evaluate(second, context=document)
    assert caught.value.code == IMPLEMENTATION_BUDGET_CODE
    # A fresh session starts a fresh ledger over the same compiled handles.
    fresh = host.session(document, limits=ExecutionLimits(max_documents=1))
    assert fresh.evaluate(second, context=document)[0].string_value == "second"


def test_concurrent_sessions_of_one_host_keep_independent_state() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    pattern = host.pattern("item[@code = $wanted]", scope=HostScope(variable_names={"wanted"}))
    expression = host.expression("current()/@code", scope=HostScope())
    document = _document()
    first, second = _items(document)
    barrier = Barrier(4, timeout=60)

    def work(index: int) -> tuple[bool, bool, str]:
        code = str(index % 2 + 1)
        variables = {"wanted": (XdmAtomic.string(code),)}
        session = host.session(document)
        # Every worker holds an open session, with its own matcher, before any
        # of them evaluates a second time.
        early = session.matches(pattern, candidate=first, variables=variables)
        barrier.wait()
        late = session.matches(pattern, candidate=second, variables=variables)
        barrier.wait()
        context = first if index % 2 == 0 else second
        return early, late, session.evaluate(expression, context=context)[0].string_value

    for index, (early, late, code) in enumerate(run_workers(barrier, work)):
        assert (early, late, code) == (index % 2 == 0, index % 2 == 1, str(index % 2 + 1))


def test_host_variable_validates_its_fields() -> None:
    with pytest.raises(TypeError, match="name and select"):
        HostVariable(1, "x")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="name and select"):
        HostVariable("n", 2)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="namespaces must be a mapping"):
        HostVariable("n", "x", namespaces=[])  # type: ignore[arg-type]
    variable = HostVariable("n", "x", namespaces={"p": "urn:p"})
    assert variable.namespaces["p"] == "urn:p"
    assert variable.as_type is None and variable.base_uri is None


def test_library_extra_namespaces_skip_default_and_xml_prefixes() -> None:
    function = _declaration(
        f'<xsl:function xmlns:xsl="{XSLT}" name="xr:check" as="xs:boolean">'
        '<xsl:param name="x" as="xs:string"/>'
        "<xsl:sequence select=\"$x != ''\"/></xsl:function>".encode()
    )
    host = XsltExpressionHost.compile(
        (function,),
        version="3.0",
        namespaces={
            "": "urn:default",
            "xml": "http://www.w3.org/XML/1998/namespace",
            "xr": "xrechnung",
        },
    )
    assert host.version == "3.0"
    # The caller-supplied prefix actually resolves the declaration's name.
    expression = host.expression("xr:check('x')", scope=HostScope(namespaces={"xr": "xrechnung"}))
    document = _document()
    assert host.session(document).evaluate(expression, context=document)[0].string_value == "true"


def test_declaration_namespace_merge_uses_only_caller_namespaces() -> None:
    one = _declaration(
        f'<xsl:function xmlns:xsl="{XSLT}" xmlns:p="urn:one" name="p:one" as="xs:string">'
        '<xsl:param name="x" as="xs:string"/><xsl:sequence select="$x"/></xsl:function>'.encode()
    )
    two = _declaration(
        f'<xsl:function xmlns:xsl="{XSLT}" name="p:two" as="xs:string">'
        '<xsl:param name="x" as="xs:string"/><xsl:sequence select="$x"/></xsl:function>'.encode()
    )
    host = XsltExpressionHost.compile((one, two), version="3.0", namespaces={"p": "urn:two"})
    document = _document()
    session = host.session(document)

    via_own = host.expression("p:one('a')", scope=HostScope(namespaces={"p": "urn:one"}))
    assert session.evaluate(via_own, context=document)[0].string_value == "a"
    via_caller = host.expression("p:two('b')", scope=HostScope(namespaces={"p": "urn:two"}))
    assert session.evaluate(via_caller, context=document)[0].string_value == "b"


def test_pattern_quantified_variables_are_not_free_references() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    pattern = host.pattern(
        "item[some $code in ('1', '3') satisfies @code = $code]", scope=HostScope()
    )
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    assert session.matches(pattern, candidate=first) is True
    assert session.matches(pattern, candidate=second) is False


# ---------------------------------------------------------------------------
# Library declarations: functions, keys, globals, decimal formats


def test_stylesheet_function_and_key() -> None:
    host = XsltExpressionHost.compile((_declaration(FUNCTION), _declaration(KEY)), version="3.0")
    scope = HostScope(namespaces={"f": MATH})
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    # One function returns twice its integer argument.
    assert session.evaluate(host.expression("f:double(21)", scope=scope), context=document) == (
        XdmAtomic.integer(42),
    )
    # One key indexes item by @code, and repeated lookups return the same nodes.
    lookup = host.expression("key('code', '2')", scope=HostScope())
    assert session.evaluate(lookup, context=first) == (second,)
    again = session.evaluate(lookup, context=second)
    assert again == (second,)
    assert again[0] is second
    # Function dispatch and key lookup compose in an expression and in a pattern.
    composed = host.expression("key('code', string(f:double(1)))", scope=scope)
    assert session.evaluate(composed, context=document)[0] is second
    pattern = host.pattern("item[key('code', @code) is current()]", scope=HostScope())
    assert session.matches(pattern, candidate=first) is True
    assert session.matches(pattern, candidate=second) is True


def test_key_cache_is_per_document_and_session() -> None:
    host = XsltExpressionHost.compile((_declaration(KEY),), version="3.0")
    lookup = host.expression("key('code', '1')", scope=HostScope())
    labelled = host.expression("key('code', '1')/string()", scope=HostScope())
    first_document = _document(b'<list><item code="1">first</item></list>')
    second_document = _document(b'<list><item code="1">second</item></list>')
    first_item = _first_item(first_document)
    second_item = _first_item(second_document)
    first_session = host.session(first_document)
    second_session = host.session(second_document)

    # The same key name and value answer with each document's own nodes.
    assert first_session.evaluate(labelled, context=first_document) == (XdmAtomic.string("first"),)
    assert second_session.evaluate(labelled, context=second_document) == (
        XdmAtomic.string("second"),
    )
    assert first_session.evaluate(lookup, context=first_document) == (first_item,)
    assert second_session.evaluate(lookup, context=second_document) == (second_item,)

    # One session answers for each document it evaluates, so the index is
    # keyed by the document as well as the key name.
    shared = host.session(first_document)
    assert shared.evaluate(lookup, context=first_document) == (first_item,)
    assert shared.evaluate(lookup, context=second_document) == (second_item,)
    assert shared.evaluate(labelled, context=second_document) == (XdmAtomic.string("second"),)

    # Two sessions over one document build two indexes.  The first session's
    # index does not reach the second before it evaluates, and is not the
    # object the second one builds.
    early = host.session(first_document)
    late = host.session(first_document)
    assert early.evaluate(lookup, context=first_document) == (first_item,)
    assert late._invocation.key_indexes == {}
    assert late.evaluate(lookup, context=first_document) == (first_item,)
    early_indexes = early._invocation.key_indexes
    late_indexes = late._invocation.key_indexes
    assert early_indexes is not late_indexes
    assert early_indexes.keys() == late_indexes.keys()
    assert len(early_indexes) == 1
    (address,) = early_indexes
    assert early_indexes[address] is not late_indexes[address]


def test_decimal_format_and_global_declaration() -> None:
    host = XsltExpressionHost.compile(
        (_declaration(FORMAT), _declaration(RATE), _declaration(SCALE)), version="3.0"
    )
    scope = HostScope(namespaces={"p": PRICE})
    document = _document()
    session = host.session(document)

    # An expression observes the compiled decimal format and the global values.
    named = host.expression("format-number($p:rate * $scale, '#.##0,00', 'p:money')", scope=scope)
    assert session.evaluate(named, context=document) == (XdmAtomic.string("1.500,00"),)
    # The same values under the default decimal format use its separators, so
    # the picture alone does not explain the named result.
    plain = host.expression("format-number($p:rate * $scale, '#,##0.00')", scope=scope)
    assert session.evaluate(plain, context=document) == (XdmAtomic.string("1,500.00"),)
    # A host compiled without the declarations does not know the global.
    bare = XsltExpressionHost.compile(version="3.0")
    with pytest.raises(XsltStaticError, match=r"XPST0008"):
        bare.expression("$p:rate", scope=scope)


@pytest.mark.parametrize("version", ["1.0", "2.0", "3.0"])
def test_declarations_serve_every_language_profile(version: str) -> None:
    declarations = tuple(_declaration(source) for source in (KEY, DEFAULT_FORMAT, RATE, SCALE))
    host = XsltExpressionHost.compile(declarations, version=version)  # type: ignore[arg-type]
    scope = HostScope(namespaces={"p": PRICE})
    document = _document()
    session = host.session(document)

    assert session.evaluate(host.expression("key('code', '1')", scope=scope), context=document) == (
        _first_item(document),
    )
    # XSLT 1.0 names no decimal format, so the default one is observed here.
    money = host.expression("format-number($p:rate * $scale, '#.##0,00')", scope=scope)
    assert session.evaluate(money, context=document) == (XdmAtomic.string("1.500,00"),)


def test_declarations_follow_the_selected_language_profile() -> None:
    # xsl:function does not exist in XSLT 1.0; a native 1.0 host rejects it.
    with pytest.raises(XsltStaticError, match=r"XTSE0010.*xsl:function"):
        XsltExpressionHost.compile((_declaration(FUNCTION),), version="1.0")
    # Nor does use-when, on a declaration the profile otherwise accepts.
    conditional = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" name="v" use-when="true()"/>'.encode()
    )
    with pytest.raises(XsltStaticError, match=r"XTSE0090.*use-when"):
        XsltExpressionHost.compile((conditional,), version="1.0")
    assert XsltExpressionHost.compile((_declaration(KEY),), version="1.0").version == "1.0"


def test_global_values_belong_to_each_session() -> None:
    host = XsltExpressionHost.compile((_declaration(ITEMS),), version="3.0")
    expression = host.expression("$items", scope=HostScope())
    single = _document(b'<list><item code="1"/></list>')
    double = _document()

    # A global evaluates against the primary document of its own session.
    assert host.session(single).evaluate(expression, context=single) == (XdmAtomic.integer(1),)
    assert host.session(double).evaluate(expression, context=double) == (XdmAtomic.integer(2),)


def test_library_globals_bind_in_expressions_and_patterns() -> None:
    wanted = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" xmlns:p="{PRICE}" name="p:wanted" '
        "select=\"'2'\"/>".encode()
    )
    host = XsltExpressionHost.compile((wanted,), version="3.0")
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    # A scope spells a global with any prefix bound to its namespace.
    other_prefix = HostScope(namespaces={"price": PRICE})
    expression = host.expression("$price:wanted", scope=other_prefix)
    assert session.evaluate(expression, context=document) == (XdmAtomic.string("2"),)

    # A pattern that references the global is bound by the invocation, so the
    # unsupplied-variable guard does not fire and the pattern matches.
    pattern = host.pattern("item[@code = $p:wanted]", scope=HostScope(namespaces={"p": PRICE}))
    assert session.matches(pattern, candidate=first) is False
    assert session.matches(pattern, candidate=second) is True


def test_an_unsupplied_scope_variable_stays_unbound_beside_a_global() -> None:
    host = XsltExpressionHost.compile((_declaration(RATE),), version="3.0")
    pattern = host.pattern("item[@code = $wanted]", scope=HostScope(variable_names={"wanted"}))
    document = _document()

    # ``wanted`` is a scope variable, not the library's global: no supplied
    # value is an error rather than a masked non-match.
    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        host.session(document).matches(pattern, candidate=_first_item(document))


def test_a_supplied_scope_variable_shadows_a_library_global() -> None:
    failing = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" name="wanted" select="1 div 0"/>'.encode()
    )
    host = XsltExpressionHost.compile((failing,), version="3.0")
    scope = HostScope(variable_names={"wanted"})
    expression = host.expression("$wanted", scope=scope)
    pattern = host.pattern("item[@code = $wanted]", scope=scope)
    document = _document()
    first, second = _items(document)
    session = host.session(document)
    supplied = {"wanted": (XdmAtomic.string("2"),)}

    assert session.evaluate(expression, context=document, variables=supplied) == supplied["wanted"]
    assert session.matches(pattern, candidate=first, variables=supplied) is False
    assert session.matches(pattern, candidate=second, variables=supplied) is True
    # The shadowed global was never evaluated; its initializer divides by zero.
    assert session._invocation.globals == {}

    # Without a supplied value the scope declaration is unbound: a same-named
    # library global never fills it.
    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        session.evaluate(expression, context=document)
    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        session.matches(pattern, candidate=first)
    # Neither failed use evaluated the shadowed global.
    assert session._invocation.globals == {}


def test_an_unsupplied_scope_variable_never_takes_the_global_value() -> None:
    value = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" name="wanted" select="&quot;global&quot;"/>'.encode()
    )
    host = XsltExpressionHost.compile((value,), version="3.0")
    document = _document()
    first, second = _items(document)
    conflicting = HostScope(variable_names={"wanted"})
    expression = host.expression("$wanted", scope=conflicting)
    pattern = host.pattern("item[@code = $wanted]", scope=conflicting)
    session = host.session(document)

    # An ordinary scope reads the global.
    plain = host.expression("$wanted", scope=HostScope())
    assert session.evaluate(plain, context=document) == (XdmAtomic.string("global"),)
    assert session._invocation.globals != {}

    # The scope declaration shadows it even though its value is now cached:
    # an unsupplied name is unbound, never the global's value.
    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        session.evaluate(expression, context=document)
    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        session.matches(pattern, candidate=first)

    supplied = {"wanted": (XdmAtomic.string("2"),)}
    assert session.evaluate(expression, context=document, variables=supplied) == supplied["wanted"]
    assert session.matches(pattern, candidate=first, variables=supplied) is False
    assert session.matches(pattern, candidate=second, variables=supplied) is True


def test_a_required_global_parameter_must_be_supplied_to_a_session() -> None:
    required = _declaration(f'<xsl:param xmlns:xsl="{XSLT}" name="scale" required="yes"/>'.encode())
    host = XsltExpressionHost.compile((required,), version="3.0")
    document = _document()

    with pytest.raises(XsltError, match=r"XTDE0050") as caught:
        host.session(document)
    assert "'scale'" in str(caught.value)

    session = host.session(document, parameters={"scale": "supplied"})
    assert session.evaluate(host.expression("1 + 1", scope=HostScope()), context=document) == (
        XdmAtomic.integer(2),
    )
    assert session.evaluate(host.expression("$scale", scope=HostScope()), context=document) == (
        XdmAtomic.string("supplied"),
    )


def test_the_library_keeps_the_declarations_namespaces() -> None:
    host = XsltExpressionHost.compile((_declaration(PRICED_KEY),), version="3.0")
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    # p is bound on the declaration.  A hosted expression that spells the key
    # with that prefix resolves it exactly as the declaration does.
    lookup = host.expression("key('p:code', '2')", scope=HostScope(namespaces={"p": PRICE}))
    found = session.evaluate(lookup, context=first)
    assert found == (second,)
    assert found[0] is second
    # The library root binds the declarations' prefixes and nothing else: its
    # own, and no default namespace.
    assert dict(host._stylesheet.package.namespaces) == {"xml": XML, "xsl": XSLT, "p": PRICE}


def test_a_scope_binding_selects_between_keys_with_conflicting_prefixes() -> None:
    one = "urn:first-key"
    two = "urn:second-key"
    declarations = tuple(
        _declaration(
            f'<xsl:key xmlns:xsl="{XSLT}" xmlns:p="{uri}" name="p:code" '
            f'match="item" use="@{use}"/>'.encode()
        )
        for uri, use in ((one, "first"), (two, "second"))
    )
    host = XsltExpressionHost.compile(declarations, version="3.0")
    document = XdmDocument.parse(
        b'<list><item first="1" second="2">a</item><item first="2" second="1">b</item></list>'
    )
    left, right = _items(document)
    session = host.session(document)
    source = "key('p:code', '1')"
    pattern_source = "item[key('p:code', '1') is current()]"

    # Both declarations spell the key name with p, bound to different
    # namespaces.  The hosted scope decides which declaration answers.
    for uri, expected, other in ((one, left, right), (two, right, left)):
        scope = HostScope(namespaces={"p": uri})
        found = session.evaluate(host.expression(source, scope=scope), context=document)
        assert found == (expected,)
        assert found[0] is expected
        pattern = host.pattern(pattern_source, scope=scope)
        assert session.matches(pattern, candidate=expected) is True
        assert session.matches(pattern, candidate=other) is False


def test_constructed_content_in_a_declaration_keeps_its_prefixes() -> None:
    content = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" name="sample">'
        f'<p:item xmlns:p="{PRICE}" p:code="1"/></xsl:variable>'.encode()
    )
    host = XsltExpressionHost.compile((content,), version="3.0")
    document = _document()
    expression = host.expression("name($sample/*), name($sample/*/@*)", scope=HostScope())

    # The declaration's literal content is built with the lexical prefixes its
    # elements and attributes were written with.
    assert host.session(document).evaluate(expression, context=document) == (
        XdmAtomic.string("p:item"),
        XdmAtomic.string("p:code"),
    )


def test_compile_rejects_declarations_the_library_cannot_use() -> None:
    document = _document()
    source = "http://example.org/rules.sch"
    template = _declaration(
        f'<xsl:attribute-set xmlns:xsl="{XSLT}" name="out"/>'.encode(),
        document_uri=source,
    )

    # An attribute set would compile, but nothing could ever use it: an
    # explicit unsupported feature carrying the declaration's own document and
    # location.
    with pytest.raises(XsltStaticError) as caught:
        XsltExpressionHost.compile((template,), version="3.0")

    assert caught.value.code == UNSUPPORTED_FEATURE_CODE
    assert caught.value.uri == source
    assert caught.value.location is not None
    assert caught.value.location.path[-1].name == f"{{{XSLT}}}attribute-set"
    assert "xsl:attribute-set" in str(caught.value)

    # Elements outside the XSLT namespace, and nodes that are not elements,
    # are not declarations at all: an XSLT-namespaced attribute is not one
    # whatever its local name.
    foreign = _declaration(f'<pattern xmlns="{SCHEMATRON}" id="p"/>'.encode())
    version = _declaration(f'<xsl:template xmlns:xsl="{XSLT}" xsl:key="1"/>'.encode())
    not_declarations = (
        (foreign,),
        (document,),
        (template.attribute("match"),),
        (version.attribute(f"{{{XSLT}}}key"),),
        ("<xsl:key/>",),
    )
    for declarations in not_declarations:
        with pytest.raises(TypeError, match="declaration"):
            XsltExpressionHost.compile(declarations, version="3.0")  # type: ignore[arg-type]
    assert XsltExpressionHost.compile((), version="3.0").version == "3.0"


def test_the_library_module_is_never_read_through_the_policy() -> None:
    policy = _MemoryPolicy(error=AssertionError("the synthetic library reached the policy"))
    hosts = (
        XsltExpressionHost.compile(version="3.0", resource_policy=policy),
        XsltExpressionHost.compile(
            (_declaration(KEY), _declaration(FUNCTION)),
            version="3.0",
            resource_policy=policy,
        ),
    )

    for host in hosts:
        document = _document()
        result = host.session(document).evaluate(
            host.expression("1 + 1", scope=HostScope()), context=document
        )
        assert result == (XdmAtomic.integer(2),)
    document = _document()
    result = (
        hosts[1]
        .session(document)
        .evaluate(hosts[1].expression("key('code', '2')", scope=HostScope()), context=document)
    )
    assert result == _items(document)[1:]
    assert policy.reads == []


def test_included_modules_are_read_through_the_policy() -> None:
    module = (
        f'<xsl:transform xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}" version="3.0">'
        f"{TRIPLED.decode()}</xsl:transform>"
    ).encode()
    included = _declaration(
        f'<xsl:include xmlns:xsl="{XSLT}" href="triple.xsl"/>'.encode(),
        base_uri="http://example.org/library/main.xsl",
    )
    target = "http://example.org/library/triple.xsl"
    read = (target, None, "schema")

    # The include is a real module: the policy authorizes it.
    policy = _MemoryPolicy({target: module})
    host = XsltExpressionHost.compile((included,), version="3.0", resource_policy=policy)
    document = _document()
    expression = host.expression("f:triple(5)", scope=HostScope(namespaces={"f": MATH}))
    assert host.session(document).evaluate(expression, context=document) == (XdmAtomic.integer(15),)
    assert policy.reads == [read]

    # A denied include fails the compilation and keeps the policy error.
    denied = _MemoryPolicy()
    with pytest.raises(XsltStaticError, match=r"XTSE0165") as caught:
        XsltExpressionHost.compile((included,), version="3.0", resource_policy=denied)

    assert isinstance(caught.value.cause, ResourcePolicyError)
    assert denied.reads == [read]


def test_declarations_from_several_documents_compose_one_library() -> None:
    # Each include is the root element of its own document, so both carry the
    # same node identifier where they come from.
    library = "http://example.org/library/"
    body = f'<xsl:transform xmlns:xsl="{XSLT}" xmlns:f="{MATH}" xmlns:xs="{XSD}" version="3.0">'
    modules = {
        library + "a.xsl": f"{body}<xsl:function name='f:a' as='xs:integer'>"
        "<xsl:sequence select='1'/></xsl:function></xsl:transform>",
        library + "b.xsl": f"{body}<xsl:function name='f:b' as='xs:integer'>"
        "<xsl:sequence select='2'/></xsl:function></xsl:transform>",
    }
    includes = tuple(
        _declaration(
            f'<xsl:include xmlns:xsl="{XSLT}" href="{name}"/>'.encode(),
            document_uri=library + main,
            base_uri=library + main,
        )
        for name, main in (("a.xsl", "main-a.xsl"), ("b.xsl", "main-b.xsl"))
    )
    assert {declaration.node_id for declaration in includes} == {1}
    policy = _MemoryPolicy({uri: source.encode() for uri, source in modules.items()})
    host = XsltExpressionHost.compile(includes, version="3.0", resource_policy=policy)
    document = _document()
    both = host.expression("f:a() + f:b()", scope=HostScope(namespaces={"f": MATH}))

    # Both includes resolve to their own module, so both functions are usable.
    assert host.session(document).evaluate(both, context=document) == (XdmAtomic.integer(3),)
    assert sorted(str(read[0]) for read in policy.reads) == sorted(modules)


def test_used_packages_supply_declarations_in_xslt_3() -> None:
    use = _declaration(f'<xsl:use-package xmlns:xsl="{XSLT}" name="urn:math:package"/>'.encode())
    host = XsltExpressionHost.compile(
        (use,), version="3.0", resolver=PackageResolver.from_sources(PACKAGE)
    )
    document = _document()

    result = host.session(document).evaluate(
        host.expression("f:triple(5)", scope=HostScope(namespaces={"f": MATH})), context=document
    )

    assert result == (XdmAtomic.integer(15),)
    # xsl:use-package is XSLT 3.0; the native 2.0 profile rejects it.
    with pytest.raises(XsltStaticError, match=r"XTSE0010"):
        XsltExpressionHost.compile(
            (use,), version="2.0", resolver=PackageResolver.from_sources(PACKAGE)
        )


def test_declarations_keep_their_source_and_base_uri() -> None:
    schema = (
        f'<schema xmlns="{SCHEMATRON}" xmlns:xsl="{XSLT}" xmlns:q="{MATH}" queryBinding="xslt3">'
        f"<title>Rules</title>"
        f'<xsl:function name="q:base" as="xs:string" xmlns:xs="{XSD}">'
        '<xsl:sequence select="static-base-uri()"/></xsl:function>'
        '<xsl:variable name="limit" select="$missing"/></schema>'
    ).encode()
    document = XdmDocument.parse(
        schema,
        source_name="rules.sch",
        document_uri="http://example.org/rules.sch",
        base_uri="http://example.org/rules.sch",
    )
    function, variable = _foreign(document)

    # A declaration sees the base URI of the document it came from, not the
    # host's, and its prefix bindings travel with it.
    host = XsltExpressionHost.compile(
        (function,), version="3.0", base_uri="http://example.org/elsewhere/"
    )
    instance = _document()
    base = host.expression("q:base()", scope=HostScope(namespaces={"q": MATH}))
    expected = XdmAtomic.string("http://example.org/rules.sch")
    assert host.session(instance).evaluate(base, context=instance) == (expected,)

    # A static error inside a declaration names the original document and the
    # path to the offending element.
    with pytest.raises(XsltStaticError, match=r"XPST0008") as caught:
        XsltExpressionHost.compile((variable,), version="3.0")

    error = caught.value
    assert error.uri == "rules.sch"
    assert error.location is not None
    assert error.location.source == "rules.sch"
    assert [step.name for step in error.location.path] == [
        f"{{{SCHEMATRON}}}schema",
        f"{{{XSLT}}}variable",
    ]


# ---------------------------------------------------------------------------
# Hosted value templates, sequence types, and external parameters


def test_value_templates_expand_literals_escapes_expressions_and_variables() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope(variable_names={"wanted"})
    source = "a{{b}}{1 + 1}-{$wanted}-{1, 2}"
    avt = host.attribute_value_template(source, scope=scope)
    tvt = host.text_value_template(source, scope=scope, expand_text=True)
    document = _document()
    variables = {"wanted": (XdmAtomic.string("w"),)}

    assert isinstance(avt, HostedAttributeValueTemplate)
    assert isinstance(tvt, HostedTextValueTemplate)
    assert repr(avt) == f"HostedAttributeValueTemplate({source!r})"
    assert repr(tvt) == f"HostedTextValueTemplate({source!r})"
    with pytest.raises(FrozenInstanceError):
        avt.source = "other"  # type: ignore[misc]

    session = host.session(document)
    expected = "a{b}2-w-1 2"
    assert session.evaluate_template(avt, context=document, variables=variables) == expected
    assert session.evaluate_template(tvt, context=document, variables=variables) == expected


def test_text_value_templates_are_literal_until_expansion_is_requested() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    source = "literal {not-an-expression}"
    tvt = host.text_value_template(source, scope=HostScope())
    document = _document()

    assert tvt.compiled.expand_text is False
    assert host.session(document).evaluate_template(tvt, context=document) == source


@pytest.mark.parametrize("attribute", [True, False], ids=["avt", "tvt"])
def test_value_templates_bind_current_inside_nested_predicates(attribute: bool) -> None:
    host = XsltExpressionHost.compile(version="3.0")
    source = "{count(//item[@code = current()/@code])}"
    if attribute:
        template = host.attribute_value_template(source, scope=HostScope())
    else:
        template = host.text_value_template(source, scope=HostScope(), expand_text=True)
    document = _document()
    first, second = _items(document)
    session = host.session(document)

    assert session.evaluate_template(template, context=first) == "1"
    assert session.evaluate_template(template, context=second) == "1"
    assert session.evaluate_template(template, context=document) == "0"


def test_value_template_errors_follow_the_session_boundary() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    other = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)

    with pytest.raises(XsltStaticError, match=r"XTSE0370"):
        host.attribute_value_template("a}b", scope=HostScope())
    with pytest.raises(XsltStaticError, match=r"XTSE0370"):
        host.text_value_template("a}b", scope=HostScope(), expand_text=True)
    with pytest.raises(ValueError, match="expand_text must be a boolean or None"):
        host.text_value_template("a", scope=HostScope(), expand_text="yes")  # type: ignore[arg-type]

    expression = host.expression("1", scope=HostScope())
    with pytest.raises(TypeError, match="HostedAttributeValueTemplate or HostedTextValueTemplate"):
        session.evaluate_template(expression, context=document)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="different XsltExpressionHost"):
        session.evaluate_template(
            other.attribute_value_template("x", scope=HostScope()), context=document
        )
    with pytest.raises(XsltDynamicError, match=r"\[FOAR0001\]"):
        session.evaluate_template(
            host.attribute_value_template("{1 div 0}", scope=HostScope()), context=document
        )


def test_value_template_never_substitutes_a_global_for_a_scope_variable() -> None:
    failing = _declaration(
        f'<xsl:variable xmlns:xsl="{XSLT}" name="wanted" select="1 div 0"/>'.encode()
    )
    host = XsltExpressionHost.compile((failing,), version="3.0")
    template = host.attribute_value_template(
        "{$wanted}", scope=HostScope(variable_names={"wanted"})
    )
    document = _document()

    with pytest.raises(XsltDynamicError, match=r"\[XPST0008\].*'wanted'"):
        host.session(document).evaluate_template(template, context=document)
    # The shadowed global is never evaluated, and a supplied value wins.
    assert (
        host.session(document).evaluate_template(
            template, context=document, variables={"wanted": (XdmAtomic.string("v"),)}
        )
        == "v"
    )


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(RuntimeError("uncoded defect"), id="uncoded"),
        pytest.param(TimeoutError("the case exceeded its budget"), id="alarm"),
    ],
)
def test_value_template_unconverted_failures_keep_their_identity(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    host = XsltExpressionHost.compile(version="3.0")
    template = host.attribute_value_template("{1 + 1}", scope=HostScope())
    document = _document()
    monkeypatch.setattr(XPathEngine, "evaluate", _raise(failure))

    with pytest.raises(type(failure)) as caught:
        host.session(document).evaluate_template(template, context=document)

    assert caught.value is failure
    assert caught.value.__cause__ is None


def test_sequence_type_coercion_uses_the_engine_conversion_rules() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope()
    document = _document()
    session = host.session(document)
    one_or_more = host.sequence_type("xs:integer+", scope=scope)
    optional = host.sequence_type("xs:integer?", scope=scope)
    zero_or_more = host.sequence_type("xs:integer*", scope=scope)

    assert isinstance(one_or_more, HostedSequenceType)
    assert repr(one_or_more) == "HostedSequenceType('xs:integer+')"
    assert session.coerce((XdmAtomic.integer(1), XdmAtomic.integer(2)), one_or_more) == (
        XdmAtomic.integer(1),
        XdmAtomic.integer(2),
    )
    # The engine's _coerce_sequence casts this lexical string to xs:integer;
    # the host neither stringifies nor hand-casts it.
    assert session.coerce("3", optional) == (XdmAtomic.integer(3),)
    assert session.coerce((), optional) == ()
    assert session.coerce((), zero_or_more) == ()
    assert session.coerce((1, 2), zero_or_more) == (
        XdmAtomic.integer(1),
        XdmAtomic.integer(2),
    )


@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_sequence_type_coercion_applies_the_active_profile(version: str) -> None:
    host = XsltExpressionHost.compile(version=version)  # type: ignore[arg-type]
    any_items = host.sequence_type("item()*", scope=HostScope())
    session = host.session(_document())

    with pytest.raises(XsltDynamicError) as caught:
        session.coerce({"a": 1}, any_items)

    assert caught.value.code == "XPTY0004"


def test_sequence_type_coercion_accepts_xdm_3_item_kinds_in_xslt_3() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    any_items = host.sequence_type("item()*", scope=HostScope())
    session = host.session(_document())

    (value,) = session.coerce({"a": 1}, any_items)

    assert isinstance(value, XdmMap)


def test_sequence_type_coercion_carries_a_structured_location() -> None:
    declaration = _declaration(
        f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" as="xs:integer"/>'.encode()
    )
    location = declaration.source_location()
    host = XsltExpressionHost.compile(version="3.0")
    integer = host.sequence_type("xs:integer", scope=HostScope(), location=location)
    session = host.session(_document())

    with pytest.raises(XsltError) as caught:
        session.coerce("no", integer, label="let 'n'")

    assert caught.value.location is location
    assert caught.value.uri == location.source


def test_sequence_type_failures_are_typed_and_carry_provenance() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    other = XsltExpressionHost.compile(version="3.0")
    one_or_more = host.sequence_type("xs:integer+", scope=HostScope())
    session = host.session(_document())

    with pytest.raises(XsltError) as cardinality:
        session.coerce((), one_or_more, label="let 'n'")
    assert cardinality.value.code == "XTTE0570"
    assert "let 'n'" in str(cardinality.value)
    assert "xs:integer+" in str(cardinality.value)

    with pytest.raises(XsltError) as typed:
        session.coerce(
            (XdmAtomic.string("no"),), one_or_more, code="XTTE0590", label="parameter 'n'"
        )
    assert typed.value.code == "XTTE0590"
    assert "parameter 'n'" in str(typed.value)

    with pytest.raises(TypeError, match="HostedSequenceType"):
        session.coerce((), "xs:integer")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="different XsltExpressionHost"):
        session.coerce((), other.sequence_type("xs:integer", scope=HostScope()))
    with pytest.raises(XsltStaticError, match=r"XPST0051"):
        host.sequence_type("xs:not-a-type", scope=HostScope())


def test_external_parameters_use_defaults_and_stay_session_local() -> None:
    host = XsltExpressionHost.compile((_declaration(PARAMETER),), version="3.0")
    expression = host.expression("$scale", scope=HostScope())
    document = _document()

    assert host.session(document).evaluate(expression, context=document) == (
        XdmAtomic.integer(1000),
    )
    supplied = host.session(document, parameters={"scale": 5})
    assert supplied.evaluate(expression, context=document) == (XdmAtomic.integer(5),)
    # A later session starts from the declaration's default, not the last value.
    assert host.session(document).evaluate(expression, context=document) == (
        XdmAtomic.integer(1000),
    )


def test_external_parameter_keys_accept_expanded_and_lexical_names() -> None:
    host = XsltExpressionHost.compile((_declaration(PRICED_PARAMETER),), version="3.0")
    expression = host.expression("$p:rate", scope=HostScope(namespaces={"p": PRICE}))
    document = _document()

    for key in ("{urn:price}rate", "Q{urn:price}rate", "p:rate"):
        session = host.session(document, parameters={key: 7})
        assert session.evaluate(expression, context=document) == (XdmAtomic.integer(7),)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("rate", "rate"),
        ("p:rate", "{urn:price}rate"),
        ("{urn:price}rate", "{urn:price}rate"),
        ("Q{urn:price}rate", "{urn:price}rate"),
        ("Q{}rate", "rate"),
    ],
)
def test_parameter_name_expansion_forms(key: str, expected: str) -> None:
    assert expand_parameter_name(key, {"p": "urn:price"}) == expected


@pytest.mark.parametrize(
    "key",
    ["", "1rate", "p:", ":rate", "a:b:c", "{urn:price", "Q{urn:price", "{urn:price}", "q:rate"],
)
def test_parameter_name_expansion_rejects_invalid_forms(key: str) -> None:
    with pytest.raises(ValueError):
        expand_parameter_name(key, {"p": "urn:price"})
    with pytest.raises(TypeError, match="parameter name must be a string"):
        expand_parameter_name(1, {})  # type: ignore[arg-type]


def test_parameter_name_expansion_treats_an_empty_uri_prefix_as_no_namespace() -> None:
    assert expand_parameter_name("p:rate", {"p": ""}) == "rate"
    assert expand_parameter_name("Q{}rate", {"p": "urn:price"}) == "rate"


def test_empty_uri_parameter_keys_name_a_no_namespace_parameter() -> None:
    host = XsltExpressionHost.compile((_declaration(PARAMETER),), version="3.0")
    expression = _host_expression(host, "$scale")
    document = _document()

    for key in ("scale", "Q{}scale"):
        session = host.session(document, parameters={key: 3})
        assert session.evaluate(expression, context=document) == (XdmAtomic.integer(3),)


def test_parameter_supply_rejects_unknown_duplicate_and_static_names() -> None:
    host = XsltExpressionHost.compile((_declaration(PRICED_PARAMETER),), version="3.0")
    document = _document()

    with pytest.raises(ValueError, match="unknown stylesheet parameter 'missing'"):
        host.session(document, parameters={"missing": 1})
    with pytest.raises(ValueError, match="duplicate stylesheet parameter"):
        host.session(
            document,
            parameters={"{urn:price}rate": 1, "Q{urn:price}rate": 2},
        )
    static = XsltExpressionHost.compile((_declaration(STATIC_PARAMETER),), version="3.0")
    with pytest.raises(ValueError, match="static"):
        static.session(document, parameters={"scale": 1})
    with pytest.raises(TypeError, match="parameters must be a mapping or None"):
        host.session(document, parameters=[("rate", 1)])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="parameter names must be strings"):
        host.session(document, parameters={1: 1})  # type: ignore[dict-item]


def test_required_and_typed_parameters_fail_before_evaluation() -> None:
    document = _document()
    required = XsltExpressionHost.compile((_declaration(REQUIRED_PARAMETER),), version="3.0")

    with pytest.raises(XsltError) as missing:
        required.session(document)
    assert missing.value.code == "XTDE0050"
    assert "'scale'" in str(missing.value)
    # Supplying the required parameter succeeds without evaluating anything.
    assert required.session(document, parameters={"scale": "ok"}) is not None

    typed = XsltExpressionHost.compile((_declaration(TYPED_PARAMETER),), version="3.0")
    with pytest.raises(XsltError) as cardinality:
        typed.session(document, parameters={"count": ()})
    assert cardinality.value.code == "XTTE0590"
    assert "xs:integer+" in str(cardinality.value)
    with pytest.raises(XsltError) as invalid:
        typed.session(document, parameters={"count": ("not-an-integer",)})
    assert invalid.value.code == "XTTE0590"


def test_implicitly_mandatory_parameters_fail_at_session_priming() -> None:
    document = _document()
    mandatory = XsltExpressionHost.compile(
        (
            _declaration(
                f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" '
                'as="xs:integer"/>'.encode()
            ),
        ),
        version="3.0",
    )
    optional = XsltExpressionHost.compile(
        (
            _declaration(
                f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" '
                'as="xs:integer?"/>'.encode()
            ),
        ),
        version="3.0",
    )
    defaulted = XsltExpressionHost.compile(
        (
            _declaration(
                f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" '
                'as="xs:integer" select="5"/>'.encode()
            ),
        ),
        version="3.0",
    )
    empty = XsltExpressionHost.compile(
        (
            _declaration(
                f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" '
                'as="empty-sequence()"/>'.encode()
            ),
        ),
        version="3.0",
    )

    # XSLT 3.0 section 9.2.2: no default and a type that excludes the empty
    # sequence make the parameter implicitly mandatory.
    with pytest.raises(XsltError) as missing:
        mandatory.session(document)
    assert missing.value.code == "XTDE0050"
    assert "'n'" in str(missing.value)

    # An optional type is not mandatory and behaves as the empty sequence.
    optional_session = optional.session(document)
    assert optional_session.evaluate(_host_expression(optional, "$n"), context=document) == ()
    # A default keeps an otherwise mandatory type optional.
    defaulted_session = defaulted.session(document)
    assert defaulted_session.evaluate(_host_expression(defaulted, "$n"), context=document) == (
        XdmAtomic.integer(5),
    )
    # empty-sequence() admits the empty sequence, so it is not mandatory.
    empty_session = empty.session(document)
    assert empty_session.evaluate(_host_expression(empty, "$n"), context=document) == ()


def _host_expression(host: XsltExpressionHost, source: str) -> HostedExpression:
    """Compile one unscoped expression for a parameter test."""
    return host.expression(source, scope=HostScope())


def test_parameters_reach_keys_documents_and_value_templates_per_session() -> None:
    host = XsltExpressionHost.compile((_declaration(KEY), _declaration(PARAMETER)), version="3.0")
    template = host.attribute_value_template(
        "{$scale}:{key('code', '1')/string()}", scope=HostScope()
    )
    expression = host.expression("$scale", scope=HostScope())
    document = _document()
    first, _ = _items(document)
    barrier = Barrier(4, timeout=60)

    def work(index: int) -> tuple[str, XdmSequence]:
        session = host.session(document, parameters={"scale": index + 1})
        barrier.wait()
        text = session.evaluate_template(template, context=first)
        barrier.wait()
        value = session.evaluate(expression, context=document)
        return text, value

    for index, (text, value) in enumerate(run_workers(barrier, work)):
        assert text == f"{index + 1}:a"
        assert value == (XdmAtomic.integer(index + 1),)
    # The key index and the parameter value never cross sessions.
    assert host.session(document).evaluate(expression, context=document) == (
        XdmAtomic.integer(1000),
    )


def test_xsl_template_is_rejected_in_xslt_1_0() -> None:
    source = "http://example.org/rules.sch"
    declaration = _declaration(TEMPLATE, document_uri=source)

    with pytest.raises(XsltStaticError) as caught:
        XsltExpressionHost.compile((declaration,), version="1.0")

    # Nothing in a native 1.0 host can invoke a template: functions do not
    # exist there, so an inert template is rejected instead of admitted.
    assert caught.value.code == UNSUPPORTED_FEATURE_CODE
    assert caught.value.uri == source
    assert caught.value.location is not None
    assert caught.value.location.path[-1].name == f"{{{XSLT}}}template"
    assert "xsl:template" in str(caught.value)


@pytest.mark.parametrize("version", ["2.0", "3.0"])
def test_xsl_templates_are_invoked_from_a_hosted_function_body(version: str) -> None:
    declarations = tuple(
        _declaration(source)
        for source in (
            CALLS_NAMED_TEMPLATE,
            NAMED_TEMPLATE,
            CALLS_MATCH_TEMPLATE,
            MATCH_TEMPLATE,
        )
    )
    host = XsltExpressionHost.compile(declarations, version=version)  # type: ignore[arg-type]
    document = _document()
    scope = HostScope(namespaces={"f": MATH})
    session = host.session(document)

    named = host.expression("f:from-named()", scope=scope)
    matched = host.expression("f:from-match(/list/item[1])", scope=scope)
    assert session.evaluate(named, context=document) == (XdmAtomic.string("from-named"),)
    assert session.evaluate(matched, context=document) == (XdmAtomic.string("from-match"),)


@pytest.mark.parametrize("version", ["2.0", "3.0"])
def test_imported_schema_types_reach_host_handles(version: str) -> None:
    host = XsltExpressionHost.compile((_declaration(TYPED_SCHEMA),), version=version)  # type: ignore[arg-type]
    scope = HostScope(namespaces={"t": "urn:types"})
    document = _document()
    session = host.session(document)
    code = host.sequence_type("t:code", scope=scope)

    (value,) = session.coerce("ABC", code)
    assert value.type_name == "{urn:types}code"
    assert value.lexical == "ABC"
    with pytest.raises(XsltError) as invalid:
        session.coerce("AB", code)
    assert invalid.value.code == "XTTE0570"

    # The schema-aware static context also resolves a schema-element test.
    element = host.expression("self::schema-element(t:amount)", scope=scope)
    assert session.evaluate(element, context=document.root_element) == ()


def test_xsl_import_schema_follows_the_language_profile() -> None:
    with pytest.raises(XsltStaticError, match=r"XTSE0010.*xsl:import-schema"):
        XsltExpressionHost.compile((_declaration(INLINE_SCHEMA),), version="1.0")


def test_top_level_xsl_accumulator_is_admitted_and_evaluable_in_xslt_3() -> None:
    host = XsltExpressionHost.compile((_declaration(ACCUMULATOR),), version="3.0")
    document = _document(b"<list><item/><item/></list>")
    before = host.expression(
        "accumulator-before('a:count')", scope=HostScope(namespaces={"a": MATH})
    )
    after = host.expression("accumulator-after('a:count')", scope=HostScope(namespaces={"a": MATH}))
    session = host.session(document)

    assert session.evaluate(before, context=document) == (XdmAtomic.integer(0),)
    assert session.evaluate(after, context=document) == (XdmAtomic.integer(2),)


@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_xsl_accumulator_follows_the_language_profile(version: str) -> None:
    with pytest.raises(XsltStaticError, match=r"XTSE0010.*xsl:accumulator"):
        XsltExpressionHost.compile((_declaration(ACCUMULATOR),), version=version)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Session documents: registration, loading, authorization


def test_primary_document_is_registered_under_its_document_uri() -> None:
    policy = _MemoryPolicy({PRIMARY: b'<list><item code="1">reloaded</item></list>'})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    primary = XdmDocument.parse(
        b'<list><item code="1">supplied</item></list>', document_uri=PRIMARY, base_uri=PRIMARY
    )
    session = host.session(primary, limits=ExecutionLimits(max_documents=1))
    expression = host.expression("doc(document-uri(/))", scope=HostScope())

    # doc() of the primary document's own URI is the supplied document.  It is
    # not re-read through the policy or charged to the document budget.
    found = session.evaluate(expression, context=primary)
    assert found == (primary,)
    assert found[0] is primary
    text = host.expression("doc(document-uri(/))//item/string()", scope=HostScope())
    assert session.evaluate(text, context=primary) == (XdmAtomic.string("supplied"),)
    assert session.load_document(PRIMARY) is primary
    assert policy.reads == []
    assert session._invocation.budget.documents == 0
    # A pattern's doc() finds the registered document too.
    pattern = host.pattern(f"doc('{PRIMARY}')//item", scope=HostScope())
    assert session.matches(pattern, candidate=_first_item(primary)) is True
    assert session.matches(pattern, candidate=primary.root_element) is False

    # A document without a document URI registers nothing.
    anonymous = _document()
    bare = host.session(anonymous)
    assert bare._invocation.documents == {}
    assert bare.evaluate(expression, context=anonymous) == ()


def test_load_document_follows_space_rules_but_the_primary_is_supplied() -> None:
    module = (
        f'<xsl:transform xmlns:xsl="{XSLT}" version="3.0">'
        f'<xsl:strip-space elements="list"/></xsl:transform>'
    ).encode()
    included_uri = "http://example.org/library/spaces.xsl"
    loaded_uri = "urn:loaded"
    included = _declaration(
        f'<xsl:include xmlns:xsl="{XSLT}" href="spaces.xsl"/>'.encode(),
        base_uri="http://example.org/library/main.xsl",
    )
    policy = _MemoryPolicy(
        {included_uri: module, loaded_uri: b"<list> <item>loaded</item> </list>"}
    )
    host = XsltExpressionHost.compile((included,), version="3.0", resource_policy=policy)
    primary = XdmDocument.parse(
        b"<list> <item>supplied</item> </list>", document_uri=PRIMARY, base_uri=PRIMARY
    )
    session = host.session(primary)

    # The supplied tree is the tree its caller sees: its own whitespace stays,
    # and its URI names that same object.
    assert session.load_document(PRIMARY) is primary
    assert [child.kind for child in primary.root_element.children].count(NodeKind.TEXT) == 2

    # A document the session loads follows the included module's strip-space
    # declaration, and the session keeps that one tree for the URI.
    loaded = session.load_document(loaded_uri)
    assert loaded is not primary
    assert NodeKind.TEXT not in {child.kind for child in loaded.root_element.children}
    assert session.load_document(loaded_uri) is loaded
    text = host.expression(f"count(doc('{loaded_uri}')/list/text())", scope=HostScope())
    assert session.evaluate(text, context=primary) == (XdmAtomic.integer(0),)
    # A different resolution request for a held document is served from the
    # registry without another read.
    variant = session._invocation.document_resources.resolve(
        loaded_uri, base=None, validation="preserve"
    )
    assert NodeKind.TEXT not in {child.kind for child in variant.root_element.children}
    # The include and the document were each read once.
    assert [source for source, _, _ in policy.reads] == [included_uri, loaded_uri]


def test_a_supplied_document_uri_still_authorizes_text_reads() -> None:
    policy = _MemoryPolicy({PRIMARY: b"raw text"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    primary = XdmDocument.parse(b"<list/>", document_uri=PRIMARY, base_uri=PRIMARY)
    session = host.session(primary)
    expression = host.expression(f"unparsed-text('{PRIMARY}')", scope=HostScope())

    # The supplied document is not read as a document, but a text resource
    # under the same URI is not that document and keeps its authorization.
    assert session.evaluate(expression, context=primary) == (XdmAtomic.string("raw text"),)
    assert policy.reads == [(PRIMARY, None, "text")]


def test_load_document_registers_and_reuses_document(tmp_path: Any) -> None:
    target = tmp_path / "lookup.xml"
    target.write_text("<lookup>found</lookup>", encoding="utf-8")
    other = tmp_path / "other.xml"
    other.write_text("<other/>", encoding="utf-8")
    uri = target.as_uri()
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document, limits=ExecutionLimits(max_documents=1))

    first = session.load_document(uri)
    second = session.load_document(uri)

    # One local URI is loaded once; the session then returns the same document.
    assert first is second
    assert first is not document
    assert first.root_element.string_value == "found"
    assert session._invocation.documents == {uri: first}
    loaded = host.expression(f"doc('{uri}')", scope=HostScope())
    assert session.evaluate(loaded, context=document) == (first,)
    # The single load is this session's one document.
    with pytest.raises(XsltDynamicError) as caught:
        session.load_document(other.as_uri())
    assert caught.value.code == IMPLEMENTATION_BUDGET_CODE

    # Another session starts with an empty registry.
    fresh = host.session(document)
    again = fresh.load_document(uri)
    assert again is not first
    assert again.root_element.string_value == "found"
    assert fresh._invocation.documents == {uri: again}
    with pytest.raises(TypeError, match="document URI must be a string"):
        fresh.load_document(42)  # type: ignore[arg-type]


def test_load_document_resolves_relative_references() -> None:
    base = "file:///library/base/"
    other = "file:///library/other/"
    policy = _MemoryPolicy(
        {LOOKUP: b"<lookup/>", base + "data.xml": b"<data/>", other + "data.xml": b"<other/>"}
    )
    based = XsltExpressionHost.compile(version="3.0", base_uri=base, resource_policy=policy)
    document = _document()
    session = based.session(document)

    # A relative reference resolves against the given base, else the host's.
    assert session.load_document("data.xml") is session.load_document(base + "data.xml")
    overridden = session.load_document("data.xml", base_uri=other)
    assert overridden.root_element.name == "other"
    assert overridden is session.load_document(other + "data.xml")
    assert session.load_document(LOOKUP).root_element.name == "lookup"
    sources = sorted(str(read[0]) for read in policy.reads)
    assert sources == sorted([base + "data.xml", other + "data.xml", LOOKUP])

    # With no base to resolve against, a relative reference is an XSLT error.
    rootless = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    with pytest.raises(XsltDynamicError, match=r"\[XTDE1162\].*'data\.xml'"):
        rootless.session(document).load_document("data.xml")


def test_remote_document_requires_authorization(tmp_path: Any) -> None:
    target = tmp_path / "local.xml"
    target.write_text("<local/>", encoding="utf-8")
    uri = target.as_uri()
    read = (uri, None, "instance")
    denying = _MemoryPolicy()
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()

    # The file exists, but the session's policy decides every read: its own
    # error is what the caller sees and the local-file default never runs.
    session = host.session(document, resource_policy=denying)
    with pytest.raises(ResourcePolicyError, match="not an available document"):
        session.load_document(uri)
    local = host.expression(f"doc('{uri}')", scope=HostScope())
    with pytest.raises(ResourcePolicyError, match="not an available document"):
        session.evaluate(local, context=document)
    assert denying.reads == [read, read]
    assert session._invocation.documents == {}

    # Without a policy a remote URI is unavailable and nothing is fetched.
    with pytest.raises(XsltDynamicError, match=r"\[FODC0002\]"):
        host.session(document).load_document("https://example.org/remote.xml")


def test_budget_alarm_escapes_pattern_error_masking() -> None:
    declarations = (_declaration(FUNCTION), _declaration(KEYED_BY_FUNCTION))
    host = XsltExpressionHost.compile(declarations, version="3.0")
    pattern = host.pattern("item[key('code', @code * 2)]", scope=HostScope())
    document = _document()
    first, second = _items(document)

    # Unbounded, the key index is built through the stylesheet function and
    # the pattern matches every item.
    session = host.session(document)
    assert session.matches(pattern, candidate=first) is True
    assert session.matches(pattern, candidate=second) is True

    # A budget the index build exhausts stops the evaluation inside the
    # pattern.  The alarm escapes the error masking instead of a non-match.
    tight = host.session(document, limits=ExecutionLimits(max_steps=2))
    with pytest.raises(XsltDynamicError) as caught:
        tight.matches(pattern, candidate=first)

    assert caught.value.code == IMPLEMENTATION_BUDGET_CODE


@pytest.mark.parametrize(
    ("version", "kept"),
    [("2.0", ("recent",)), ("3.0", ("recent", "latest"))],
)
def test_conditional_declarations_see_the_hosts_version(
    version: str, kept: tuple[str, ...]
) -> None:
    # A declaration is linked under the library root, so its use-when is
    # evaluated against the host's version as it would be in a stylesheet.
    values = {"recent": 1, "latest": 2}
    conditions = {
        # format-integer arrives with XSLT 2.0 and contains-token with 3.0.
        "recent": "function-available('format-integer')",
        "latest": "function-available('contains-token')",
    }
    declarations = tuple(
        _declaration(
            f'<xsl:variable xmlns:xsl="{XSLT}" name="{name}" select="{values[name]}" '
            f'use-when="{conditions[name]}"/>'.encode()
        )
        for name in values
    )
    host = XsltExpressionHost.compile(declarations, version=version)  # type: ignore[arg-type]
    document = _document()
    session = host.session(document)

    for name, value in values.items():
        if name in kept:
            expression = host.expression(f"${name}", scope=HostScope())
            assert session.evaluate(expression, context=document) == (XdmAtomic.integer(value),)
        else:
            with pytest.raises(XsltStaticError, match=r"XPST0008"):
                host.expression(f"${name}", scope=HostScope())


def test_concurrent_sessions_keep_separate_keys_and_globals() -> None:
    host = XsltExpressionHost.compile((_declaration(KEY), _declaration(ITEMS)), version="3.0")
    expression = host.expression("key('code', '1')/string(), $items", scope=HostScope())
    documents = tuple(
        XdmDocument.parse(f'<list><item code="1">item{index}</item></list>'.encode())
        for index in range(2)
    )
    barrier = Barrier(4, timeout=60)

    def work(index: int) -> tuple[XdmSequence, XdmSequence]:
        # Two workers share each document; every worker has its own session.
        document = documents[index % 2]
        session = host.session(document)
        early = session.evaluate(expression, context=document)
        barrier.wait()
        late = session.evaluate(expression, context=document)
        barrier.wait()
        return early, late

    for index, (early, late) in enumerate(run_workers(barrier, work)):
        expected = (XdmAtomic.string(f"item{index % 2}"), XdmAtomic.integer(1))
        assert early == late == expected


def test_session_steps_share_the_execution_budget() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    session = host.session(document)

    session.take_step()
    assert session.budget_exhaustion() is None

    tight = host.session(document, limits=ExecutionLimits(max_steps=1))
    tight.take_step()
    with pytest.raises(XsltDynamicError) as caught:
        tight.take_step()

    assert caught.value.code == IMPLEMENTATION_BUDGET_CODE
    assert tight.budget_exhaustion() == ("max_steps", 1, 2)
    # A fresh session starts a fresh ledger over the same compiled handles.
    fresh = host.session(document, limits=ExecutionLimits(max_steps=1))
    fresh.take_step()
    assert fresh.budget_exhaustion() is None


def test_session_without_policy_inheritance_is_local_only(tmp_path: Path) -> None:
    local = tmp_path / "local.xml"
    local.write_text("<local/>", encoding="utf-8")
    policy = _MemoryPolicy({LOOKUP: b"<lookup>host</lookup>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=policy)
    document = _document()
    remote = host.expression(f"doc('{LOOKUP}')", scope=HostScope())
    on_disk = host.expression(f"doc('{local.as_uri()}')/*/name()", scope=HostScope())
    session = host.session(document, inherit_policy=False)

    assert session.evaluate(on_disk, context=document)[0].string_value == "local"
    with pytest.raises(XsltDynamicError, match=r"\[FODC0002\]"):
        session.evaluate(remote, context=document)
    # The compile-time policy is never consulted by a later validation.
    assert policy.reads == []
    assert policy.purposes() == []


def test_session_policy_authorizes_remote_documents() -> None:
    document_name = "https://example.test/document.xml"
    policy = _MemoryPolicy({document_name: b"<remote/>"})
    host = XsltExpressionHost.compile(version="3.0")
    document = _document()
    expression = host.expression(f"doc('{document_name}')/*/name()", scope=HostScope())

    session = host.session(document, resource_policy=policy)

    assert session.evaluate(expression, context=document)[0].string_value == "remote"
    assert policy.reads == [(document_name, None, "instance")]


def test_sequence_type_coercion_strict_uses_function_conversion_only() -> None:
    host = XsltExpressionHost.compile(version="3.0")
    scope = HostScope()
    session = host.session(_document())
    integer = host.sequence_type("xs:integer", scope=scope)
    boolean = host.sequence_type("xs:boolean", scope=scope)

    for value, sequence_type in (("3", integer), ("true", boolean)):
        with pytest.raises(XsltError) as caught:
            session.coerce(value, sequence_type, label="variable 'n'", strict=True)
        assert caught.value.code == "XTTE0570"

    assert session.coerce(XdmAtomic.untyped_atomic("3"), integer, strict=True) == (
        XdmAtomic.integer(3),
    )


def test_the_implicitly_mandatory_rule_applies_only_under_xslt_3() -> None:
    document = _document()
    declaration = _declaration(
        f'<xsl:param xmlns:xsl="{XSLT}" xmlns:xs="{XSD}" name="n" as="xs:integer"/>'.encode()
    )
    xslt2 = XsltExpressionHost.compile((declaration,), version="2.0")

    # XSLT 2.0 defines no implicitly mandatory parameter, so a session opens
    # without a supplied value instead of failing with XTDE0050.
    session = xslt2.session(document)
    with pytest.raises(XsltError) as failure:
        session.evaluate(_host_expression(xslt2, "$n"), context=document)
    assert failure.value.code == "XTTE0590"


def test_hosted_node_builder_constructs_detached_literal_content() -> None:
    builder = HostedNodeBuilder(base_uri="urn:base")
    element = builder.element(
        "{urn:example}item",
        attributes=(("{urn:example}code", "p", "x"),),
        namespaces={"p": "urn:example"},
        base_uri="urn:base",
        prefix="p",
    )
    builder.append(element, builder.text("value", base_uri="urn:base"))
    root = builder.finish(element)

    # A typed literal element is its own tree root: no document parent.
    assert root.parent is None
    assert root.document is not None
    assert root.attribute("{urn:example}code").string_value == "x"
    assert root.string_value == "value"

    document = HostedNodeBuilder.result_tree((root,), base_uri="urn:base")
    assert document.root_element.name == "{urn:example}item"
    assert document.root_element.string_value == "value"


def test_session_resources_preserve_xml_parser_configuration() -> None:
    from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
    from pyxsd.xslt.expression_host import _SessionResources
    from pyxsd.xslt.runtime.resources import DocumentResources

    policy = _MemoryPolicy({"urn:limited": b"<root><child/></root>"})
    resources = DocumentResources(
        {},
        policy=policy,
        _xml_policy=XmlParserPolicy.strict(),
        _xml_limits=XmlLimits(max_depth=1),
    )
    session = _SessionResources.over(resources)

    assert session._xml_policy == XmlParserPolicy.strict()
    assert session._xml_limits == XmlLimits(max_depth=1)
    with pytest.raises(ResourcePolicyError, match="max_depth=1"):
        session.resolve("urn:limited", base=None)
