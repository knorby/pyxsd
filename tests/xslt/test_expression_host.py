"""The XSLT expression host: XSLT evaluation without a transformation.

A native validator that is not a stylesheet (Schematron is the first) still
needs the processor's static contexts, pattern matching, context functions,
document resources, and execution budget.  These tests pin that seam: host
namespaces and variables reaching compiled expressions and patterns,
``current()`` surviving nested predicates, XSLT effective-boolean-value and
pattern error-masking rules, error identity at the session boundary, and
mutable state that never crosses a session.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import FrozenInstanceError
from threading import Barrier
from typing import Any

import pytest
from elementpath.exceptions import ElementPathZeroDivisionError
from tests.xslt.support import element_children, run_workers

from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xdm import XdmAtomic, XdmSequence
from pyxsd.xdm.nodes import XdmDocument, XdmNode
from pyxsd.xpath.engine import XPathEngine
from pyxsd.xslt.errors import (
    IMPLEMENTATION_BUDGET_CODE,
    XsltDynamicError,
    XsltError,
    XsltStaticError,
)
from pyxsd.xslt.expression_host import (
    HostedExpression,
    HostedPattern,
    HostScope,
    XsltExpressionHost,
)
from pyxsd.xslt.runtime.frames import ExecutionLimits

CATALOGUE = "urn:catalogue"
CATALOGUE_DOCUMENT = b"""
<list xmlns:p="urn:catalogue">
  <p:item id="a">first</p:item>
  <p:item id="b">second</p:item>
</list>
"""
CODE_DOCUMENT = b'<list><item code="1">a</item><item code="2">b</item></list>'
LOOKUP = "urn:lookup"


def _document(xml: bytes = CODE_DOCUMENT) -> XdmDocument:
    return XdmDocument.parse(xml)


def _items(document: XdmDocument) -> tuple[XdmNode, XdmNode]:
    first, second = element_children(document.root_element)
    return first, second


def _raise(error: BaseException) -> Callable[..., Any]:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise error

    return fail


class _MemoryPolicy:
    """A resource policy that serves fixed documents and records every read.

    The host's in-memory library module arrives as a byte stream with the
    ``schema`` purpose.  Named documents are served from *documents* with the
    ``instance`` purpose, or refused with *error* when one is configured.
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
        content = getattr(source, "getvalue", None)
        if content is not None:
            return ResourceData("<memory>", content())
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


def test_compile_defers_xslt_declarations_to_the_library_module() -> None:
    declaration = _document(
        b'<xsl:key xmlns:xsl="http://www.w3.org/1999/XSL/Transform" '
        b'name="code" match="item" use="@code"/>'
    ).root_element

    with pytest.raises(NotImplementedError, match="declarations"):
        XsltExpressionHost.compile((declaration,), version="3.0")
    assert XsltExpressionHost.compile((), version="3.0").version == "3.0"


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
    assert policy.purposes() == ["schema", "instance"]


def test_session_policy_replaces_the_host_policy() -> None:
    host_policy = _MemoryPolicy({LOOKUP: b"<lookup>host</lookup>"})
    session_policy = _MemoryPolicy({LOOKUP: b"<lookup>session</lookup>"})
    host = XsltExpressionHost.compile(version="3.0", resource_policy=host_policy)
    document = _document()
    expression = host.expression(f"doc('{LOOKUP}')", scope=HostScope())
    session = host.session(document, resource_policy=session_policy)

    assert session.evaluate(expression, context=document)[0].string_value == "session"
    assert host_policy.purposes() == ["schema"]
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
