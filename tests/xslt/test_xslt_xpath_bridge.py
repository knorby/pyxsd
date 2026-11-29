"""XSLT-defined XPath functions and per-evaluation dynamic context.

These tests are corpus-independent.  They pin the bridge between the XSLT
runtime and XPath evaluation: the instruction current item, direct versus
dynamic function-item calls, group/merge/regex/accumulator state contracts,
documents, keys, system properties, function availability, formatting state,
stable date/time values, and invocation isolation.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from tests.xslt.support import stylesheet as _stylesheet

from pyxsd.xdm import XdmAtomic, XdmSequence
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xpath.engine import XPathEngine
from pyxsd.xpath.environment import ExpressionEnvironment, Focus, XPathStaticContext
from pyxsd.xpath.functions import ContextFunction
from pyxsd.xslt import XsltProcessor
from pyxsd.xslt.compiler.packages import PackageResolver
from pyxsd.xslt.errors import XsltError, XsltStaticError
from pyxsd.xslt.runtime.functions import (
    ABSENT,
    XsltContextBridge,
    xslt_function_declarations,
)
from pyxsd.xslt.runtime.transformation import Transformation

XSLT_NS = "http://www.w3.org/1999/XSL/Transform"
XSD_NS = "http://www.w3.org/2001/XMLSchema"
FN_NS = "http://www.w3.org/2005/xpath-functions"
MY_NS = "urn:my"

stylesheet = partial(_stylesheet, namespaces={"my": MY_NS})


def transform(
    source: bytes,
    input_source: bytes | None = None,
    *,
    initial_template: str | None = None,
    delivery: str = "raw",
    **options: Any,
):
    compiled = XsltProcessor().compile(io.BytesIO(source))
    arguments: dict[str, Any] = dict(delivery=delivery, **options)
    if initial_template is not None:
        arguments["initial_template"] = initial_template
    if input_source is not None:
        arguments["source"] = input_source
    return compiled.transform(**arguments)


def error_code(call: Callable[[], object]) -> str | None:
    with pytest.raises(Exception) as caught:
        call()
    return str(getattr(caught.value, "code", "")).rsplit(":", 1)[-1]


def bridge(**state: Any) -> XsltContextBridge:
    transformation = Transformation()
    return XsltContextBridge(transformation, **state)


def _document() -> XdmDocument:
    return XdmDocument.parse(b"<doc><item id='a'>one</item><item id='b'>two</item></doc>")


# ---------------------------------------------------------------------------
# Profile-aware function surface


def test_function_declarations_follow_the_effective_profile() -> None:
    three = xslt_function_declarations("3.0")
    assert three["fn:current"] == 0
    assert three["fn:current-group"] == 0
    assert three["fn:current-merge-group"] == (0, 1)
    assert three["fn:regex-group"] == 1
    assert three["fn:accumulator-before"] == 1
    assert three["fn:available-system-properties"] == 0

    two = xslt_function_declarations("2.0")
    assert two["fn:current"] == 0
    assert two["fn:current-group"] == 0
    assert "fn:accumulator-before" not in two
    assert "fn:current-merge-group" not in two
    assert "fn:available-system-properties" not in two

    with pytest.raises(ValueError, match="version"):
        xslt_function_declarations("4.0")


def test_two_point_zero_modules_compile_legal_functions_only() -> None:
    current = stylesheet(
        """
        <xsl:template name="main"><xsl:sequence select="current()"/></xsl:template>
        """,
        version="2.0",
    )
    result = transform(current, b"<doc/>", initial_template="main")
    assert isinstance(result.principal[0], XdmDocument)

    unsupported = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="accumulator-before('x')"/>
        </xsl:template>
        """,
        version="2.0",
    )
    with pytest.raises(XsltStaticError) as caught:
        XsltProcessor().compile(io.BytesIO(unsupported))
    assert caught.value.code == "XPST0017"

    legacy = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="starts-with(generate-id(/*), 'ID')"/>
          <xsl:sequence select="count(key('by-id', 'a'))"/>
        </xsl:template>
        """,
        version="2.0",
    )
    assert transform(legacy, b'<doc><item id="a"/></doc>', initial_template="main").principal == (
        XdmAtomic.boolean(True),
        XdmAtomic.integer(1),
    )


# ---------------------------------------------------------------------------
# current() semantics


def test_current_uses_the_instruction_item_not_predicate_focus() -> None:
    source = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence
            select="string-join(//item[@ref = current()/doc/@target]/@id, ',')"/>
        </xsl:template>
        """
    )
    result = transform(
        source,
        b'<doc target="b"><item id="a" ref="b"/><item id="b" ref="a"/></doc>',
    )
    assert result.principal == (XdmAtomic.string("a"),)


def test_current_follows_template_rule_transitions() -> None:
    source = stylesheet(
        """
        <xsl:template match="/">
          <xsl:apply-templates select="doc/item"/>
        </xsl:template>
        <xsl:template match="item">
          <xsl:sequence
            select="string-join(//item[@ref = current()/@ref]/@id, ',')"/>
        </xsl:template>
        """
    )
    result = transform(
        source,
        b'<doc><item id="a" ref="b"/><item id="b" ref="a"/></doc>',
    )
    assert result.principal == (XdmAtomic.string("a"), XdmAtomic.string("b"))


def test_current_returns_the_entry_item_for_direct_calls() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="string(current())"/>
          <xsl:sequence select="string(current()/doc/item[1]/@id)"/>
        </xsl:template>
        """
    )
    result = transform(
        source,
        b'<doc><item id="a">one</item></doc>',
        initial_template="main",
    )
    assert result.principal == (XdmAtomic.string("one"), XdmAtomic.string("a"))


def test_current_dynamic_invocation_has_absent_context() -> None:
    forms = (
        "current#0()",
        "function-lookup(QName('http://www.w3.org/2005/xpath-functions', 'current'), 0)()",
        "let $f := current#0 return $f()",
        "let $f := function-lookup("
        "QName('http://www.w3.org/2005/xpath-functions', 'current'), 0) return $f()",
    )
    for expression in forms:
        source = stylesheet(
            f"""
            <xsl:template name="main">
              <xsl:sequence select="{expression}"/>
            </xsl:template>
            """
        )
        assert (
            error_code(
                lambda source=source: transform(
                    source,
                    b"<doc/>",
                    initial_template="main",
                )
            )
            == "XTDE1360"
        )


def test_stylesheet_functions_start_with_absent_focus_and_no_caller_locals() -> None:
    current = stylesheet(
        """
        <xsl:function name="my:probe-current">
          <xsl:sequence select="current()"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:variable name="local" select="'caller'"/>
          <xsl:sequence select="my:probe-current()"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(current, b"<doc/>", initial_template="main")) == "XTDE1360"

    focus = stylesheet(
        """
        <xsl:function name="my:probe-focus">
          <xsl:sequence select="name(.)"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:sequence select="my:probe-focus()"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(focus, b"<doc/>", initial_template="main")) == "XPDY0002"

    locals_ = stylesheet(
        """
        <xsl:function name="my:echo" as="xs:string">
          <xsl:param name="value" as="xs:string"/>
          <xsl:sequence select="$value"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:variable name="value" select="'caller'"/>
          <xsl:sequence select="my:echo('argument')"/>
          <xsl:sequence select="$value"/>
        </xsl:template>
        """
    )
    assert transform(locals_, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("argument"),
        XdmAtomic.string("caller"),
    )


def test_function_lookup_and_original_function_item_closure(tmp_path: Path) -> None:
    simple = stylesheet(
        """
        <xsl:function name="my:inc" as="xs:integer">
          <xsl:param name="value" as="xs:integer"/>
          <xsl:sequence select="$value + 1"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:sequence select="my:inc#1(41)"/>
          <xsl:sequence
            select="function-lookup(QName('urn:my', 'inc'), 1)(41)"/>
        </xsl:template>
        """
    )
    assert transform(simple, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.integer(42),
        XdmAtomic.integer(42),
    )

    library = tmp_path / "library.xsl"
    library.write_text(
        f"""<xsl:package name="urn:library" package-version="1.0"
            xmlns:xsl="{XSLT_NS}" xmlns:xs="{XSD_NS}" xmlns:my="{MY_NS}" version="3.0">
          <xsl:function name="my:label" as="xs:string" visibility="public">
            <xsl:param name="value" as="xs:string"/>
            <xsl:sequence select="concat('base:', $value)"/>
          </xsl:function>
        </xsl:package>""",
        encoding="utf-8",
    )
    principal = tmp_path / "principal.xsl"
    principal.write_text(
        f"""<xsl:package name="urn:principal" package-version="1.0"
            xmlns:xsl="{XSLT_NS}" xmlns:xs="{XSD_NS}" xmlns:my="{MY_NS}" version="3.0">
          <xsl:use-package name="urn:library" package-version="1.0">
            <xsl:override>
              <xsl:function name="my:label" as="xs:string" visibility="public">
                <xsl:param name="value" as="xs:string"/>
                <xsl:variable name="original"
                  select="function($argument) {{ xsl:original($argument) }}"/>
                <xsl:sequence select="concat('over:', $original($value))"/>
              </xsl:function>
            </xsl:override>
          </xsl:use-package>
          <xsl:template name="xsl:initial-template" visibility="public">
            <xsl:sequence select="my:label('x')"/>
          </xsl:template>
        </xsl:package>""",
        encoding="utf-8",
    )
    compiled = XsltProcessor(resolver=PackageResolver.from_sources(library)).compile(principal)
    assert compiled.transform().principal == (XdmAtomic.string("over:base:x"),)


# ---------------------------------------------------------------------------
# Group, merge, regex, and accumulator state contracts


def test_group_and_merge_state_is_absent_by_default() -> None:
    group = stylesheet(
        """
        <xsl:template name="main"><xsl:sequence select="current-group()"/></xsl:template>
        """
    )
    assert error_code(lambda: transform(group, b"<doc/>", initial_template="main")) == "XTDE1061"

    grouping_key = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="current-grouping-key()"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(grouping_key, b"<doc/>", initial_template="main"))
        == "XTDE1071"
    )

    merge_group = stylesheet(
        """
        <xsl:template name="main"><xsl:sequence select="current-merge-group()"/></xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(merge_group, b"<doc/>", initial_template="main")) == "XTDE3480"
    )

    merge_key = stylesheet(
        """
        <xsl:template name="main"><xsl:sequence select="current-merge-key()"/></xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(merge_key, b"<doc/>", initial_template="main")) == "XTDE3510"
    )


def test_group_and_merge_function_items_do_not_retain_state() -> None:
    forms = (
        ("current-group#0()", "XTDE1061"),
        ("current-grouping-key#0()", "XTDE1071"),
        ("current-merge-group#0()", "XTDE3480"),
        ("current-merge-key#0()", "XTDE3510"),
    )
    for expression, expected in forms:
        source = stylesheet(
            f"""
            <xsl:template name="main">
              <xsl:sequence select="{expression}"/>
            </xsl:template>
            """
        )
        assert (
            error_code(
                lambda source=source: transform(
                    source,
                    b"<doc/>",
                    initial_template="main",
                )
            )
            == expected
        )


def test_group_merge_and_regex_state_transitions_are_explicit() -> None:
    document = _document()
    first, second = document.root_element.children
    key = XdmAtomic.string("group")

    grouped = bridge(
        group=(first,),
        grouping_key=(key,),
    )
    assert grouped.current_group() == (first,)
    assert grouped.current_grouping_key() == (key,)
    cleared = grouped.cleared_for_call()
    assert grouped.current_group() == (first,)
    with pytest.raises(XsltError) as caught:
        cleared.current_group()
    assert caught.value.code == "XTDE1061"
    with pytest.raises(XsltError) as caught:
        cleared.current_grouping_key()
    assert caught.value.code == "XTDE1071"

    merged = bridge(
        merge_group={"left": (first,), "right": (second,)},
        merge_sources=("left", "right"),
        merge_key=(key,),
    )
    assert merged.current_merge_group() == (first, second)
    assert merged.current_merge_group("right") == (second,)
    with pytest.raises(XsltError) as caught:
        merged.current_merge_group("missing")
    assert caught.value.code == "XTDE3490"
    assert merged.current_merge_key() == (key,)
    with pytest.raises(XsltError) as caught:
        merged.cleared_for_call().current_merge_group()
    assert caught.value.code == "XTDE3480"
    with pytest.raises(XsltError) as caught:
        merged.cleared_for_call().current_merge_key()
    assert caught.value.code == "XTDE3510"

    regex = bridge(regex_captures=("whole", "capture", ""))
    assert regex.regex_group(0) == "whole"
    assert regex.regex_group(1) == "capture"
    assert regex.regex_group(2) == ""
    assert regex.regex_group(3) == ""
    assert regex.regex_group(-1) == ""
    assert regex.cleared_for_call().regex_group(0) == ""


def test_regex_group_is_empty_outside_analyze_string() -> None:
    direct = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="concat('[', regex-group(0), ']')"/>
          <xsl:sequence select="regex-group#1(1)"/>
        </xsl:template>
        """
    )
    assert transform(direct, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("[]"),
        XdmAtomic.string(""),
    )


def test_accumulator_functions_are_explicitly_unavailable() -> None:
    for name in ("accumulator-before", "accumulator-after"):
        source = stylesheet(
            f"""
            <xsl:template name="main">
              <xsl:sequence select="{name}('missing')"/>
            </xsl:template>
            """
        )
        assert (
            error_code(lambda source=source: transform(source, b"<doc/>", initial_template="main"))
            == "XTDE3340"
        )

    dynamic = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="accumulator-before#1('missing')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(dynamic, b"<doc/>", initial_template="main")) == "XTDE3340"


# ---------------------------------------------------------------------------
# Documents, keys, and identifiers


def test_document_resolves_the_stylesheet_module_and_denies_other_resources(
    tmp_path: Path,
) -> None:
    compiled = _compiled_stylesheet(
        tmp_path,
        """
        <xsl:template name="main">
          <xsl:sequence select="count(document('')/xsl:stylesheet)"/>
          <xsl:sequence select="count(document('')/xsl:stylesheet/xsl:template)"/>
        </xsl:template>
        """,
    )
    assert compiled.transform(initial_template="main").principal == (
        XdmAtomic.integer(1),
        XdmAtomic.integer(1),
    )

    denied = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="document('urn:missing')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(denied, b"<doc/>", initial_template="main")) == "FODC0002"

    file_denied = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="document('file:///etc/passwd')"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(file_denied, b"<doc/>", initial_template="main")) == "FODC0002"
    )

    bad_node = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="document('urn:missing', 1)"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(bad_node, b"<doc/>", initial_template="main")) == "XPTY0004"


def test_keys_use_expression_and_explicit_document_arguments() -> None:
    source = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="string-join(key('by-id', 'b')/@id, ',')"/>
          <xsl:sequence
            select="string-join(key('by-id', ('a', 'b'), /*)/@id, ',')"/>
        </xsl:template>
        """
    )
    assert transform(
        source, b'<doc><item id="a"/><item id="b"/></doc>', initial_template="main"
    ).principal == (
        XdmAtomic.string("b"),
        XdmAtomic.string("a,b"),
    )

    absent = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="key('by-id', 'b')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(absent, initial_template="main")) == "XTDE1270"


def test_unparsed_entity_uri_checks_context_and_returns_empty_uri() -> None:
    absent = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="unparsed-entity-uri('entity')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(absent, initial_template="main")) == "XPDY0002"

    contextual = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="string(unparsed-entity-uri('entity', /*))"/>
        </xsl:template>
        """
    )
    assert transform(contextual, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string(""),
    )


# ---------------------------------------------------------------------------
# System properties and availability


def test_system_properties_and_availability() -> None:
    source = stylesheet(
        """
        <xsl:function name="my:inc" as="xs:integer">
          <xsl:param name="value" as="xs:integer"/>
          <xsl:sequence select="$value + 1"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:sequence select="system-property('xsl:version')"/>
          <xsl:sequence select="system-property('xsl:missing')"/>
          <xsl:sequence select="function-available('fn:current')"/>
          <xsl:sequence select="function-available('fn:current', 0)"/>
          <xsl:sequence select="function-available('fn:current', 1)"/>
          <xsl:sequence select="function-available('my:inc', 1)"/>
          <xsl:sequence select="function-available('my:missing')"/>
          <xsl:sequence select="function-available('accumulator-before')"/>
          <xsl:sequence select="element-available('xsl:template')"/>
          <xsl:sequence select="element-available('xsl:not-real')"/>
          <xsl:sequence select="element-available('my:instruction')"/>
          <xsl:sequence select="type-available('xs:string')"/>
          <xsl:sequence select="type-available('xs:not-real')"/>
          <xsl:sequence
            select="some $name in available-system-properties()
                    satisfies local-name-from-QName($name) = 'version'"/>
        </xsl:template>
        """
    )
    assert transform(source, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("3.0"),
        XdmAtomic.string(""),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
    )


def test_availability_functions_report_invalid_eqnames() -> None:
    invalid = {
        "system-property('missing:name')": "XTDE1390",
        "function-available('missing:name')": "XTDE1400",
        "type-available('missing:name')": "XTDE1428",
        "element-available('missing:name')": "XTDE1440",
    }
    for expression, expected in invalid.items():
        source = stylesheet(
            f"""
            <xsl:template name="main">
              <xsl:sequence select="{expression}"/>
            </xsl:template>
            """
        )
        assert (
            error_code(lambda source=source: transform(source, b"<doc/>", initial_template="main"))
            == expected
        )


def test_two_point_zero_availability_rejects_three_point_zero_functions() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="function-available('accumulator-before')"/>
          <xsl:sequence select="function-available('current-merge-group')"/>
          <xsl:sequence select="function-available('regex-group')"/>
        </xsl:template>
        """,
        version="2.0",
    )
    assert transform(source, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
    )


# ---------------------------------------------------------------------------
# Formatting and stable date/time


def test_formatting_uses_package_decimal_formats_and_stable_time() -> None:
    source = stylesheet(
        """
        <xsl:decimal-format name="my:dec" decimal-separator=","
          grouping-separator="."/>
        <xsl:template name="main">
          <xsl:sequence select="format-number(1234.5, '#,##0.00')"/>
          <xsl:sequence select="format-number(1234.5, '#.##0,00', 'my:dec')"/>
          <xsl:sequence select="format-date(current-date(), '[Y]')"/>
          <xsl:sequence select="string(current-dateTime())"/>
          <xsl:sequence select="string(current-dateTime())"/>
          <xsl:sequence select="string(implicit-timezone())"/>
          <xsl:sequence select="string(implicit-timezone())"/>
        </xsl:template>
        """
    )
    values = transform(source, b"<doc/>", initial_template="main").principal
    assert [value.lexical for value in values[:3]] == ["1,234.50", "1.234,50", values[2].lexical]
    assert len(values[2].lexical) == 4
    assert values[3] == values[4]
    assert values[5] == values[6]


# ---------------------------------------------------------------------------
# Invocation isolation


def test_nested_and_independent_evaluations_do_not_leak_state() -> None:
    source = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:function name="my:date" as="xs:string">
          <xsl:sequence select="string(current-dateTime())"/>
        </xsl:function>
        <xsl:template match="/">
          <xsl:sequence select="string-join(key('by-id', doc/@target)/@id, ',')"/>
          <xsl:sequence select="string(current()/doc/@name)"/>
          <xsl:sequence select="generate-id(/*/item[1])"/>
          <xsl:sequence select="my:date()"/>
          <xsl:sequence select="string(current-dateTime())"/>
        </xsl:template>
        """
    )
    compiled = XsltProcessor().compile(io.BytesIO(source))
    first = compiled.transform(
        source=b'<doc name="one" target="b"><item id="a"/><item id="b"/></doc>',
    )
    second = compiled.transform(
        source=b'<doc name="two" target="a"><item id="a"/><item id="b"/></doc>',
    )

    assert first.principal[0] == XdmAtomic.string("b")
    assert second.principal[0] == XdmAtomic.string("a")
    assert first.principal[1] == XdmAtomic.string("one")
    assert second.principal[1] == XdmAtomic.string("two")
    assert first.principal[2].lexical.startswith("ID")
    assert second.principal[2].lexical.startswith("ID")
    assert first.principal[3] == first.principal[4]
    assert second.principal[3] == second.principal[4]


def test_failed_evaluation_does_not_poison_later_transformations() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="current#0()"/>
        </xsl:template>
        <xsl:template name="safe">
          <xsl:sequence select="()"/>
        </xsl:template>
        """
    )
    compiled = XsltProcessor().compile(io.BytesIO(source))
    assert (
        error_code(lambda: compiled.transform(source=b"<doc/>", initial_template="main"))
        == "XTDE1360"
    )
    assert compiled.transform(source=b"<doc/>", initial_template="safe").principal == ()
    assert (
        error_code(lambda: compiled.transform(source=b"<doc/>", initial_template="main"))
        == "XTDE1360"
    )


# ---------------------------------------------------------------------------
# Standalone token contract


def test_context_function_token_keeps_standalone_evaluation_non_contextual() -> None:
    document = _document()
    item = document.root_element
    seen: list[tuple[Any, tuple[XdmSequence, ...]]] = []

    def direct(context_item: Any, arguments: tuple[XdmSequence, ...]) -> XdmSequence:
        seen.append((context_item, arguments))
        return (item,)

    def dynamic(context_item: Any, arguments: tuple[XdmSequence, ...]) -> XdmSequence:
        raise XsltError("dynamic current has no context item", code="XTDE1360")

    static = XPathStaticContext(
        namespaces={"fn": FN_NS},
        functions={"fn:current": 0},
    )
    engine = XPathEngine("3.1")
    compiled = engine.compile("count(current()/item)", static)
    environment = ExpressionEnvironment(
        function_overrides={f"{{{FN_NS}}}current": ContextFunction(direct, dynamic)}
    )

    assert engine.evaluate(compiled, environment, focus=item) == (XdmAtomic.integer(2),)
    assert seen == [(item, ())]

    dynamic_compiled = engine.compile("current#0()", static)
    with pytest.raises(XsltError) as caught:
        engine.evaluate(dynamic_compiled, environment, focus=item)
    assert caught.value.code == "XTDE1360"

    absent = engine.compile("current()", static)
    assert engine.evaluate(absent, environment, focus=Focus.absent()) == (item,)


def test_bridge_absent_sentinel_is_not_an_empty_sequence() -> None:
    assert ABSENT != ()
    empty_group = bridge(group=())
    assert empty_group.current_group() == ()
    absent_group = bridge()
    with pytest.raises(XsltError) as caught:
        absent_group.current_group()
    assert caught.value.code == "XTDE1061"


def test_bridge_rejects_invalid_state_versions() -> None:
    with pytest.raises(ValueError, match="version"):
        XsltContextBridge(Transformation(), xpath_version="4.0")
    with pytest.raises(TypeError, match="current_group"):
        XsltContextBridge(Transformation(), group="not a sequence")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="current_merge_group"):
        XsltContextBridge(
            Transformation(),
            merge_group=[],  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="regex_groups"):
        XsltContextBridge(Transformation(), regex_captures="bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="namespaces"):
        XsltContextBridge(Transformation(), namespaces=[])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="idref_lookup"):
        XsltContextBridge(Transformation(), idref_lookup=1)  # type: ignore[arg-type]


def test_bridge_dynamic_idref_clears_the_context_item() -> None:
    seen: list[object] = []

    def lookup(context_item: Any, arguments: Any) -> tuple[Any, ...]:
        seen.append((context_item, arguments))
        return ()

    bridge = XsltContextBridge(Transformation(), idref_lookup=lookup)
    assert bridge._dynamic_idref(XdmAtomic.string("ignored"), ()) == ()
    assert seen == [(None, ())]


# ---------------------------------------------------------------------------
# Defensive bridge contracts and branch coverage


def test_context_function_validation_and_direct_dynamic_invocation() -> None:
    with pytest.raises(TypeError, match="direct callback"):
        ContextFunction(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="dynamic callback"):
        ContextFunction(
            lambda context_item, arguments: (),
            object(),  # type: ignore[arg-type]
        )

    function = ContextFunction(
        lambda context_item, arguments: (XdmAtomic.string("direct"),),
        lambda context_item, arguments: (XdmAtomic.string("dynamic"),),
    )
    assert function(None, ()) == (XdmAtomic.string("direct"),)
    assert function.invoke(None, ()) == (XdmAtomic.string("direct"),)
    assert function.invoke(None, (), dynamic=True) == (XdmAtomic.string("dynamic"),)
    fallback = ContextFunction(lambda context_item, arguments: (XdmAtomic.string("fallback"),))
    assert fallback.invoke(None, (), dynamic=True) == (XdmAtomic.string("fallback"),)


def test_context_function_token_requires_installed_callbacks() -> None:
    from elementpath.xpath3 import XPath31Parser

    from pyxsd.xpath.functions import ContextFunctionToken

    token = ContextFunctionToken(XPath31Parser())
    with pytest.raises(RuntimeError, match="no evaluation context"):
        token.evaluate(None)
    with pytest.raises(RuntimeError, match="no evaluation context"):
        token()
    assert "ContextFunctionToken" in repr(token)


def test_eqname_forms_and_invalid_names_in_availability_functions() -> None:
    contextual = bridge(
        namespaces={"x": "urn:x", "xs": XSD_NS, "fn": FN_NS},
        default_namespace="urn:default",
    )
    assert contextual.system_property("Q{}nothing") == ""
    assert contextual.system_property("Q{http://www.w3.org/1999/XSL/Transform}version") == "3.0"
    assert contextual.type_available("Q{http://www.w3.org/2001/XMLSchema}string")
    assert not contextual.type_available("Q{urn:missing}Thing")
    assert contextual.element_available("Q{http://www.w3.org/1999/XSL/Transform}template")
    assert not contextual.element_available("Q{urn:missing}instruction")
    assert contextual.function_available("Q{http://www.w3.org/2005/xpath-functions}current")
    assert not contextual.function_available("Q{}current")
    assert contextual.function_available("xs:string")
    assert not contextual.function_available("xs:string", 2)
    assert contextual.function_available("fn:document", 1)
    assert contextual.function_available("fn:document", 2)
    assert not contextual.function_available("fn:document", 3)

    invalid = ("", "Q{bad", "Q{urn:x}1bad", "1bad", "x:two:parts", "missing:name")
    for value in invalid:
        with pytest.raises(XsltError) as caught:
            contextual.system_property(value)
        assert caught.value.code == "XTDE1390"


def test_bridge_state_validation_and_copy_helpers() -> None:
    with pytest.raises(TypeError, match="focus"):
        bridge(focus="bad")
    with pytest.raises(TypeError, match="current_item"):
        bridge(current_item="bad")
    with pytest.raises(TypeError, match="contain XDM items"):
        bridge(group=("bad",))
    with pytest.raises(TypeError, match="current_merge_group source names"):
        bridge(merge_group={1: ()})
    with pytest.raises(TypeError, match="contain strings"):
        bridge(regex_captures=(1,))
    with pytest.raises(TypeError, match="map strings"):
        bridge(namespaces={"x": 1})
    with pytest.raises(TypeError, match="base_uri"):
        bridge(base_uri=1)
    with pytest.raises(TypeError, match="package_name"):
        bridge(package_name=1)
    with pytest.raises(TypeError, match="key_lookup"):
        bridge(key_lookup=1)

    document = _document()
    first = document.root_element.children[0]
    key = XdmAtomic.string("k")
    grouped = bridge().with_group((first,), (key,))
    assert grouped.current_group() == (first,)
    assert grouped.current_grouping_key() == (key,)
    merged = bridge().with_merge_group({"left": (first,)}, (key,))
    assert merged.current_merge_group() == (first,)
    assert merged.current_merge_key() == (key,)
    regex = bridge().with_regex_groups(("whole",))
    assert regex.regex_group(0) == "whole"


def test_schema_pool_and_stylesheet_component_availability() -> None:
    from types import SimpleNamespace

    class _Pool:
        def get_type(self, name: str) -> object | None:
            return object() if name == "{urn:types}Thing" else None

    stylesheet = SimpleNamespace(schema_pool=_Pool(), _packages={}, package=None)
    transformation = SimpleNamespace(stylesheet=stylesheet)
    typed = XsltContextBridge(transformation)  # type: ignore[arg-type]
    assert typed.type_available("Q{urn:types}Thing")
    assert not typed.type_available("Q{urn:types}Missing")

    hidden = SimpleNamespace(
        kind="function",
        name="{urn:my}f",
        hidden=True,
        abstract=False,
        arity=1,
    )
    abstract = SimpleNamespace(
        kind="function",
        name="{urn:my}g",
        hidden=False,
        abstract=True,
        arity=1,
    )
    visible = SimpleNamespace(
        kind="function",
        name="{urn:my}h",
        hidden=False,
        abstract=False,
        arity=1,
    )
    package = SimpleNamespace(
        components={
            "x": hidden,
            "y": abstract,
            "z": visible,
        },
        accumulator=lambda name: None,
    )
    stylesheet = SimpleNamespace(
        schema_pool=None,
        _packages={None: package, "pkg": package},
        package=package,
    )
    transformed = XsltContextBridge(
        SimpleNamespace(stylesheet=stylesheet),  # type: ignore[arg-type]
        namespaces={"my": "urn:my"},
    )
    assert not transformed.function_available("my:f")
    assert not transformed.function_available("my:g")
    assert transformed.function_available("my:h")
    assert transformed.function_available("my:h", 1)
    assert not transformed.function_available("my:h", 2)
    assert not transformed.function_available("my:missing", 1)


def test_bridge_document_state_and_denial_paths(tmp_path: Path) -> None:
    from types import SimpleNamespace

    document = _document()
    transformation = SimpleNamespace(documents={"urn:doc": document})
    available = XsltContextBridge(transformation)  # type: ignore[arg-type]
    assert available.document("urn:doc") == (document,)
    assert available.document("urn:doc", document.root_element) == (document,)
    overrides = available.function_overrides()
    assert overrides[f"{{{FN_NS}}}document"].direct(
        None, ((XdmAtomic.string("urn:doc"),), (document.root_element,))
    ) == (document,)

    denied = XsltContextBridge(SimpleNamespace(documents={}))  # type: ignore[arg-type]
    with pytest.raises(XsltError) as caught:
        denied.document("urn:doc")
    assert caught.value.code == "FODC0002"
    with pytest.raises(XsltError) as caught:
        denied.document("urn:doc#fragment")
    assert caught.value.code == "XTDE1160"
    with pytest.raises(XsltError) as caught:
        denied.document("")
    assert caught.value.code == "XTDE1162"

    path = tmp_path / "module.xsl"
    path.write_text(
        stylesheet(
            """
            <xsl:template name="main">
              <xsl:sequence select="count(document('')/xsl:stylesheet)"/>
            </xsl:template>
            """
        ).decode(),
        encoding="utf-8",
    )
    compiled = XsltProcessor().compile(path)
    assert compiled.transform(initial_template="main").principal == (XdmAtomic.integer(1),)


def test_accumulator_state_contract_for_a_declared_component() -> None:
    from types import SimpleNamespace

    package = SimpleNamespace(
        components={},
        accumulator=lambda name: object(),
    )
    stylesheet = SimpleNamespace(
        schema_pool=None,
        _packages={None: package},
        package=package,
    )
    declared = XsltContextBridge(SimpleNamespace(stylesheet=stylesheet))  # type: ignore[arg-type]
    for call in (declared.accumulator_before, declared.accumulator_after):
        with pytest.raises(XsltError):
            call("known")


def test_bridge_argument_helpers_reject_invalid_callbacks() -> None:
    contextual = bridge()
    overrides = contextual.function_overrides()
    system = overrides[f"{{{FN_NS}}}system-property"]
    with pytest.raises(XsltError) as caught:
        system.direct(None, ())
    assert caught.value.code == "XPTY0004"
    with pytest.raises(XsltError) as caught:
        system.direct(None, ((XdmAtomic.string("a"), XdmAtomic.string("b")),))
    assert caught.value.code == "XPTY0004"
    with pytest.raises(XsltError) as caught:
        system.direct(None, ((_document().root_element,),))
    assert caught.value.code == "XPTY0004"

    regex = overrides[f"{{{FN_NS}}}regex-group"]
    with pytest.raises(XsltError) as caught:
        regex.direct(None, ((XdmAtomic.string("not-an-integer"),),))
    assert caught.value.code == "XPTY0004"

    document = overrides[f"{{{FN_NS}}}document"]
    with pytest.raises(XsltError) as caught:
        document.direct(None, ((XdmAtomic.string("urn:x"),), ()))
    assert caught.value.code == "XPTY0004"

    entity = overrides[f"{{{FN_NS}}}unparsed-entity-uri"]
    with pytest.raises(XsltError) as caught:
        entity.direct(None, ((XdmAtomic.string("e"),), (XdmAtomic.string("x"),)))
    assert caught.value.code == "XPTY0004"


def test_environment_decimal_format_validation() -> None:
    with pytest.raises(TypeError, match="decimal format names"):
        ExpressionEnvironment(decimal_formats={1: {}})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="must be a mapping"):
        ExpressionEnvironment(decimal_formats={"x": []})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match="attributes must map"):
        ExpressionEnvironment(
            decimal_formats={"x": {"decimal-separator": 1}}  # type: ignore[dict-item]
        )
    environment = ExpressionEnvironment(
        decimal_formats={None: {"decimal-separator": ","}, "urn:x": {"zero-digit": "0"}}
    )
    assert environment.decimal_formats[None]["decimal-separator"] == ","
    with pytest.raises(ValueError, match="xslt_version"):
        XPathStaticContext(xslt_version="4.0")


def test_key_three_argument_forms_and_dynamic_invocation() -> None:
    source = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="key#2('by-id', 'a')"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(source, b'<doc><item id="a"/></doc>', initial_template="main"))
        == "XTDE1270"
    )

    explicit = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="string-join(key('by-id', 'a', /*)/@id, ',')"/>
        </xsl:template>
        """
    )
    assert transform(explicit, b'<doc><item id="a"/></doc>', initial_template="main").principal == (
        XdmAtomic.string("a"),
    )

    for third in ("()", "('x', 'y')", "'x'"):
        bad = stylesheet(
            f"""
            <xsl:key name="by-id" match="item" use="@id"/>
            <xsl:template name="main">
              <xsl:sequence select="key('by-id', 'a', {third})"/>
            </xsl:template>
            """
        )
        assert (
            error_code(
                lambda bad=bad: transform(
                    bad, b'<doc><item id="a"/></doc>', initial_template="main"
                )
            )
            == "XPTY0004"
        )


def test_dynamic_pure_context_functions_keep_their_state() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="system-property#1('xsl:version')"/>
          <xsl:sequence select="function-available#2('fn:current', 0)"/>
          <xsl:sequence select="element-available#1('xsl:template')"/>
        </xsl:template>
        """
    )
    assert transform(source, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("3.0"),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
    )


def test_unnamed_decimal_format_is_bridged() -> None:
    source = stylesheet(
        """
        <xsl:decimal-format decimal-separator="," grouping-separator="."/>
        <xsl:template name="main">
          <xsl:sequence select="format-number(1234.5, '#.##0,00')"/>
        </xsl:template>
        """
    )
    assert transform(source, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("1.234,50"),
    )


def test_standalone_key_three_argument_host_function() -> None:
    document = _document()
    first = document.root_element.children[0]
    engine = XPathEngine("3.1")
    compiled = engine.compile(
        "count(key('by-id', 'a', /*))",
    )
    environment = ExpressionEnvironment(key_indexes={"by-id": {"a": (first,)}})
    assert engine.evaluate(compiled, environment, focus=document) == (XdmAtomic.integer(1),)


def test_declared_xslt_function_arity_filters_by_version() -> None:
    one = xslt_function_declarations("1.0")
    assert one["fn:document"] == 1
    assert one["fn:function-available"] == 1
    assert one["fn:unparsed-entity-uri"] == 1
    assert "fn:current-group" not in one
    assert one["fn:current"] == 0


def test_plain_function_overrides_receive_context_and_arguments() -> None:
    document = _document()
    item = document.root_element
    seen: list[tuple[Any, tuple[XdmSequence, ...]]] = []

    def override(context_item: Any, arguments: tuple[XdmSequence, ...]) -> XdmSequence:
        seen.append((context_item, arguments))
        return (XdmAtomic.string("override"),)

    engine = XPathEngine("3.1")
    compiled = engine.compile("generate-id(.)")
    environment = ExpressionEnvironment(function_overrides={f"{{{FN_NS}}}generate-id": override})
    assert engine.evaluate(compiled, environment, focus=item) == (XdmAtomic.string("override"),)
    assert seen == [(item, ((item,),))]


# ---------------------------------------------------------------------------
# Fix round 1 regressions


def _compiled_stylesheet(tmp_path: Path, body: str, *, version: str = "3.0"):
    path = tmp_path / "stylesheet.xsl"
    path.write_text(stylesheet(body, version=version).decode(), encoding="utf-8")
    return XsltProcessor().compile(path)


def test_dynamic_function_items_keep_node_arguments(tmp_path: Path) -> None:
    source = stylesheet(
        """
        <xsl:key name="by-id" match="item" use="@id"/>
        <xsl:template name="main">
          <xsl:sequence select="string-join(key#3('by-id', 'a', /*)/@id, ',')"/>
          <xsl:sequence select="generate-id#1(/*)"/>
          <xsl:sequence select="string(unparsed-entity-uri#2('x', /*))"/>
        </xsl:template>
        """
    )
    result = transform(source, b'<doc><item id="a"/></doc>', initial_template="main")
    assert result.principal[0] == XdmAtomic.string("a")
    assert result.principal[1].lexical.startswith("ID")
    assert result.principal[2] == XdmAtomic.string("")

    compiled = _compiled_stylesheet(
        tmp_path,
        """
        <xsl:template name="main">
          <xsl:sequence select="count(document#2('', /*))"/>
        </xsl:template>
        """,
    )
    stylesheet_document = compiled.package.modules[0].document
    assert compiled.transform(
        global_context_item=stylesheet_document,
        initial_template="main",
    ).principal == (XdmAtomic.integer(1),)


def test_inline_function_calls_clear_xslt_current_state() -> None:
    direct = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="string(current()/doc/@id)"/>
        </xsl:template>
        """
    )
    assert transform(direct, b'<doc id="outer"/>', initial_template="main").principal == (
        XdmAtomic.string("outer"),
    )

    inline = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence
            select="let $f := function() { string(current()/doc/@id) } return $f()"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(inline, b'<doc id="outer"/>', initial_template="main"))
        == "XTDE1360"
    )

    higher_order = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="for-each(1, function($x) { current() })"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(higher_order, b'<doc id="outer"/>', initial_template="main"))
        == "XTDE1360"
    )


def test_pattern_predicates_use_the_xslt_bridge(tmp_path: Path) -> None:
    system_property = stylesheet(
        """
        <xsl:template match="/"><xsl:apply-templates select="doc/item"/></xsl:template>
        <xsl:template match="item[system-property('xsl:version') = '3.0']">
          <xsl:sequence select="'hit'"/>
        </xsl:template>
        """
    )
    assert transform(system_property, b"<doc><item/><item/></doc>").principal == (
        XdmAtomic.string("hit"),
        XdmAtomic.string("hit"),
    )

    regex = stylesheet(
        """
        <xsl:template match="/"><xsl:apply-templates select="doc/item"/></xsl:template>
        <xsl:template match="item[regex-group(1) = '']">
          <xsl:sequence select="'hit'"/>
        </xsl:template>
        """
    )
    assert transform(regex, b"<doc><item/><item/></doc>").principal == (
        XdmAtomic.string("hit"),
        XdmAtomic.string("hit"),
    )

    compiled = _compiled_stylesheet(
        tmp_path,
        """
        <xsl:template match="/"><xsl:apply-templates select="doc/item"/></xsl:template>
        <xsl:template match="item[document('')/xsl:stylesheet]">
          <xsl:sequence select="'hit'"/>
        </xsl:template>
        """,
    )
    assert compiled.transform(source=b"<doc><item/><item/></doc>").principal == (
        XdmAtomic.string("hit"),
        XdmAtomic.string("hit"),
    )

    other_namespace = stylesheet('<xsl:template match="item[Q{urn:other}current-group()]"/>')
    with pytest.raises(XsltStaticError) as caught:
        XsltProcessor().compile(io.BytesIO(other_namespace))
    assert caught.value.code == "XPST0017"

    for match, code in (
        ("item[current-group()]", "XTSE1060"),
        ("item[current-grouping-key()]", "XTSE1070"),
        ("item[current-merge-group()]", "XTSE3470"),
        ("item[current-merge-key()]", "XTSE3500"),
    ):
        source = stylesheet(f'<xsl:template match="{match}"/>')
        with pytest.raises(XsltStaticError) as caught:
            XsltProcessor().compile(io.BytesIO(source))
        assert caught.value.code == code


def test_dynamic_regex_group_clears_captures() -> None:
    contextual = bridge(regex_captures=("whole", "capture"))
    override = contextual.function_overrides()[f"{{{FN_NS}}}regex-group"]
    assert override.direct(None, ((XdmAtomic.integer(1),),)) == (XdmAtomic.string("capture"),)
    assert override.dynamic(None, ((XdmAtomic.integer(1),),)) == (XdmAtomic.string(""),)


def test_unparsed_entity_uri_uses_xpath_context_rules() -> None:
    non_node = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence
            select="count((1, 2)[string(unparsed-entity-uri('x')) = ''])"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(non_node, b"<doc/>")) == "XPTY0004"

    dynamic = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence select="unparsed-entity-uri#1('x')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(dynamic, b"<doc/>")) == "XPDY0002"

    absent = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="unparsed-entity-uri('x')"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(absent, initial_template="main")) == "XPDY0002"

    invalid = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence select="unparsed-entity-uri('x', ('a', 'b'))"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(invalid, b"<doc/>")) == "XPTY0004"

    contextual = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence select="string(unparsed-entity-uri('x', /*))"/>
        </xsl:template>
        """
    )
    assert transform(contextual, b"<doc/>").principal == (XdmAtomic.string(""),)


def test_document_sequences_base_nodes_and_exact_errors(tmp_path: Path) -> None:
    from types import SimpleNamespace

    first = _document()
    second = XdmDocument.parse(b"<other/>")
    transformation = SimpleNamespace(documents={"urn:a": first, "urn:b": second})
    bridge_with_documents = XsltContextBridge(transformation)  # type: ignore[arg-type]
    assert bridge_with_documents.document(()) == ()
    assert bridge_with_documents.document(
        (XdmAtomic.string("urn:a"), XdmAtomic.string("urn:b"))
    ) == (first, second)

    static = XPathStaticContext(
        namespaces={"fn": FN_NS},
        functions={"fn:document": (1, 2)},
        xslt_version="3.0",
    )
    engine = XPathEngine("3.1")
    environment = ExpressionEnvironment(
        function_overrides=bridge_with_documents.function_overrides()
    )
    assert engine.evaluate(engine.compile("count(document(()))", static), environment) == (
        XdmAtomic.integer(0),
    )
    assert engine.evaluate(
        engine.compile("count(document(('urn:a', 'urn:b')))", static), environment
    ) == (XdmAtomic.integer(2),)

    source = XdmDocument.parse(b"<doc><uri>urn:a</uri></doc>")
    assert engine.evaluate(
        engine.compile("count(document(/*/uri/text()))", static),
        environment,
        focus=source,
    ) == (XdmAtomic.integer(1),)

    static_document = XdmDocument.parse(b"<static/>", base_uri="urn:stylesheet")
    base_document = XdmDocument.parse(b"<base/>", base_uri="urn:base")
    based = XsltContextBridge(
        SimpleNamespace(documents={"urn:stylesheet": static_document, "urn:base": base_document}),  # type: ignore[arg-type]
        base_uri="urn:stylesheet",
    )
    assert based.document("") == (static_document,)
    assert based.document("", base_document.root_element) == (base_document,)

    no_base = XsltContextBridge(SimpleNamespace(documents={}))  # type: ignore[arg-type]
    with pytest.raises(XsltError) as caught:
        no_base.document((XdmAtomic.string("relative.xml"),))
    assert caught.value.code == "XTDE1162"
    with pytest.raises(XsltError) as caught:
        bridge_with_documents.document((XdmAtomic.string("urn:a#fragment"),))
    assert caught.value.code == "XTDE1160"
    with pytest.raises(XsltError) as caught:
        bridge_with_documents.document((XdmAtomic.integer(1),))
    assert caught.value.code == "XPTY0004"
    with pytest.raises(XsltError) as caught:
        bridge_with_documents.document((object(),))  # type: ignore[arg-type]
    assert caught.value.code == "XPTY0004"

    compiled = _compiled_stylesheet(
        tmp_path,
        """
        <xsl:template name="main">
          <xsl:sequence select="count(document('', /*))"/>
        </xsl:template>
        """,
    )
    stylesheet_document = compiled.package.modules[0].document
    assert compiled.transform(
        global_context_item=stylesheet_document,
        initial_template="main",
    ).principal == (XdmAtomic.integer(1),)


def test_text_and_collection_functions_require_invocation_resources() -> None:
    overrides = bridge().function_overrides()

    def invoke(name: str, *items: Any) -> XdmSequence:
        return overrides[f"{{{FN_NS}}}{name}"](None, (tuple(items),) if items else ())

    with pytest.raises(XsltError) as caught:
        invoke("unparsed-text", XdmAtomic.string("urn:text"))
    assert caught.value.code == "FOUT1170"
    with pytest.raises(XsltError) as caught:
        invoke("unparsed-text-lines", XdmAtomic.string("urn:text"))
    assert caught.value.code == "FOUT1170"
    with pytest.raises(XsltError) as caught:
        invoke("collection")
    assert caught.value.code == "FODC0002"
    with pytest.raises(XsltError) as caught:
        invoke("uri-collection", XdmAtomic.string("urn:set"))
    assert caught.value.code == "FODC0002"


def test_versions_gate_generate_id_document_and_availability() -> None:
    two = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="starts-with(generate-id(), 'ID')"/>
          <xsl:sequence select="function-available('generate-id', 0)"/>
          <xsl:sequence select="function-available('accumulator-before')"/>
          <xsl:sequence select="function-available('current-group')"/>
          <xsl:sequence select="function-available('type-available')"/>
          <xsl:sequence select="function-available('document', 2)"/>
        </xsl:template>
        """,
        version="2.0",
    )
    assert transform(two, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
    )

    one = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="starts-with(generate-id(), 'ID')"/>
          <xsl:sequence select="function-available('current-group')"/>
          <xsl:sequence select="function-available('type-available')"/>
          <xsl:sequence select="function-available('document')"/>
          <xsl:sequence select="element-available('xsl:merge')"/>
          <xsl:sequence select="element-available('xsl:template')"/>
        </xsl:template>
        """,
        version="1.0",
    )
    assert transform(one, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(False),
        XdmAtomic.boolean(True),
    )

    legal = bridge(
        xpath_version="2.0",
        xslt_version="1.0",
        namespaces={"xsl": XSLT_NS, "fn": FN_NS},
    )
    assert legal.function_available("document", 1)
    assert not legal.function_available("document", 2)
    overrides = legal.function_overrides()
    assert f"{{{FN_NS}}}current" in overrides
    assert f"{{{FN_NS}}}current-group" not in overrides
    assert f"{{{FN_NS}}}type-available" not in overrides
    assert f"{{{FN_NS}}}regex-group" not in overrides

    two_point_zero = bridge(
        xpath_version="2.0",
        xslt_version="2.0",
        namespaces={"xsl": XSLT_NS, "fn": FN_NS},
    )
    assert two_point_zero.function_available("current-group")
    assert not two_point_zero.function_available("accumulator-before")
    assert two_point_zero.function_available("generate-id", 0)
    assert not two_point_zero.element_available("xsl:merge")
    assert not two_point_zero.element_available("xsl:evaluate")
    assert not two_point_zero.element_available("xsl:mode")
    assert two_point_zero.element_available("xsl:for-each-group")
    assert two_point_zero.element_available("xsl:analyze-string")
    assert two_point_zero.element_available("xsl:number")
    assert two_point_zero.element_available("xsl:template")


def test_static_availability_and_system_property_are_honest() -> None:
    static = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="'excluded'" use-when="function-available('accumulator-before')"/>
          <xsl:sequence select="'merge'" use-when="element-available('xsl:merge')"/>
          <xsl:sequence select="'done'"/>
        </xsl:template>
        """,
        version="2.0",
    )
    assert transform(static, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("done"),
    )

    system = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="system-property('xsl:supports-dynamic-evaluation')"/>
          <xsl:sequence select="element-available('xsl:merge')"/>
          <xsl:sequence select="element-available('xsl:evaluate')"/>
          <xsl:sequence select="element-available('xsl:for-each-group')"/>
          <xsl:sequence select="element-available('xsl:analyze-string')"/>
          <xsl:sequence select="element-available('xsl:template')"/>
        </xsl:template>
        """
    )
    assert transform(system, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("yes"),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
    )


def test_static_profile_version_defaults_and_validation() -> None:
    from pyxsd.xslt.compiler.static import _effective_stylesheet_version

    def root(source: bytes):
        return XdmDocument.parse(source).root_element

    assert (
        _effective_stylesheet_version(
            root(f'<xsl:stylesheet xmlns:xsl="{XSLT_NS}" version="9.9"/>'.encode())
        )
        == "3.0"
    )
    assert (
        _effective_stylesheet_version(root(f'<xsl:stylesheet xmlns:xsl="{XSLT_NS}"/>'.encode()))
        == "3.0"
    )


def test_dynamic_generate_id_without_focus_is_an_error() -> None:
    dynamic = stylesheet(
        """
        <xsl:template match="/">
          <xsl:sequence select="generate-id#0()"/>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(dynamic, b"<doc/>")) == "XPDY0002"


def test_inline_function_calls_clear_group_merge_and_regex_state() -> None:
    document = _document()
    item = document.root_element
    key = XdmAtomic.string("key")
    contextual = bridge(
        group=(item,),
        grouping_key=(key,),
        merge_group={"source": (item,)},
        merge_sources=("source",),
        merge_key=(key,),
        regex_captures=("whole", "capture"),
    )
    static = XPathStaticContext(
        namespaces={"fn": FN_NS},
        functions={
            "fn:current-group": 0,
            "fn:current-grouping-key": 0,
            "fn:current-merge-group": (0, 1),
            "fn:current-merge-key": 0,
            "fn:regex-group": 1,
        },
        xslt_version="3.0",
    )
    engine = XPathEngine("3.1")
    environment = ExpressionEnvironment(function_overrides=contextual.function_overrides())

    for source, code in (
        ("function() { current-group() }()", "XTDE1061"),
        ("function() { current-grouping-key() }()", "XTDE1071"),
        ("function() { current-merge-group() }()", "XTDE3480"),
        ("function() { current-merge-key() }()", "XTDE3510"),
    ):
        compiled = engine.compile(source, static)
        with pytest.raises(XsltError) as caught:
            engine.evaluate(compiled, environment, focus=item)
        assert caught.value.code == code

    compiled = engine.compile("function() { regex-group(1) }()", static)
    assert engine.evaluate(compiled, environment, focus=item) == (XdmAtomic.string(""),)

    two_point_zero = bridge(
        xpath_version="2.0",
        xslt_version="2.0",
        namespaces={"fn": FN_NS},
    )
    overrides = two_point_zero.function_overrides()
    assert f"{{{FN_NS}}}current-group" in overrides
    assert f"{{{FN_NS}}}current-grouping-key" in overrides
    assert f"{{{FN_NS}}}regex-group" in overrides
    assert f"{{{FN_NS}}}type-available" in overrides
    assert f"{{{FN_NS}}}current-merge-group" not in overrides
    assert f"{{{FN_NS}}}accumulator-before" not in overrides


# ---------------------------------------------------------------------------
# Fix round 2 regressions


def test_standalone_key_three_argument_filters_the_top_tree() -> None:
    first = XdmDocument.parse(b'<doc><item id="a"/></doc>')
    second = XdmDocument.parse(b'<doc><item id="a"/></doc>')
    first_item = first.root_element.children[0]
    engine = XPathEngine("3.1")
    compiled = engine.compile("count(key('by-id', 'a', /*))")
    environment = ExpressionEnvironment(key_indexes={"by-id": {"a": (first_item,)}})

    assert engine.evaluate(compiled, environment, focus=first) == (XdmAtomic.integer(1),)
    assert engine.evaluate(compiled, environment, focus=second) == (XdmAtomic.integer(0),)
    assert (
        error_code(
            lambda: engine.evaluate(
                engine.compile("count(key('by-id', 'a', ()))"),
                environment,
                focus=first,
            )
        )
        == "XPTY0004"
    )


def test_low_version_patterns_use_their_own_function_surface() -> None:
    for version in ("1.0", "2.0"):
        source = stylesheet(
            """
            <xsl:template match="/"><xsl:apply-templates select="doc/item"/></xsl:template>
            <xsl:template match="item[not(function-available('random-number-generator'))]">
              <xsl:sequence select="'hit'"/>
            </xsl:template>
            """,
            version=version,
        )
        assert transform(source, b"<doc><item/><item/></doc>").principal == (
            XdmAtomic.string("hit"),
            XdmAtomic.string("hit"),
        )

    one = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="element-available('xsl:next-match')"/>
        </xsl:template>
        """,
        version="1.0",
    )
    assert transform(one, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.boolean(False),
    )
    two = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="element-available('xsl:next-match')"/>
        </xsl:template>
        """,
        version="2.0",
    )
    assert transform(two, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.boolean(True),
    )

    for version, match in (
        ("1.0", "item[current-group()]"),
        ("1.0", "item[current-merge-key()]"),
        ("2.0", "item[current-merge-group()]"),
    ):
        source = stylesheet(f'<xsl:template match="{match}"/>', version=version)
        with pytest.raises(XsltStaticError) as caught:
            XsltProcessor().compile(io.BytesIO(source))
        assert caught.value.code == "XPST0017"


def test_standard_system_properties_are_available() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence select="system-property('xsl:supports-higher-order-functions')"/>
          <xsl:sequence select="system-property('xsl:xsd-version')"/>
          <xsl:sequence
            select="some $name in available-system-properties()
                    satisfies local-name-from-QName($name)
                              = 'supports-higher-order-functions'"/>
          <xsl:sequence
            select="some $name in available-system-properties()
                    satisfies local-name-from-QName($name) = 'xsd-version'"/>
        </xsl:template>
        """
    )
    assert transform(source, b"<doc/>", initial_template="main").principal == (
        XdmAtomic.string("yes"),
        XdmAtomic.string("1.1"),
        XdmAtomic.boolean(True),
        XdmAtomic.boolean(True),
    )


def test_literal_result_version_does_not_change_the_profile() -> None:
    source = stylesheet(
        """
        <xsl:template name="main">
          <html version="1.0">
            <xsl:sequence select="'kept'"
              use-when="function-available('current-group')"/>
          </html>
        </xsl:template>
        """,
        version="2.0",
    )
    result = transform(source, b"<doc/>", initial_template="main", delivery="document")
    assert result.principal_tree.string_value == "kept"


def test_inline_scope_marker_does_not_collide_with_user_variables() -> None:
    direct = stylesheet(
        """
        <xsl:template name="main">
          <xsl:variable name="__pyxsd_function_scope" select="true()"/>
          <xsl:sequence select="string(current()/doc/@id)"/>
          <xsl:sequence select="$__pyxsd_function_scope"/>
        </xsl:template>
        """
    )
    assert transform(direct, b'<doc id="outer"/>', initial_template="main").principal == (
        XdmAtomic.string("outer"),
        XdmAtomic.boolean(True),
    )

    inline = stylesheet(
        """
        <xsl:template name="main">
          <xsl:sequence
            select="let $f := function($__pyxsd_function_scope) { current() }
                    return $f(false())"/>
        </xsl:template>
        """
    )
    assert (
        error_code(lambda: transform(inline, b'<doc id="outer"/>', initial_template="main"))
        == "XTDE1360"
    )


# ---------------------------------------------------------------------------
# Shared XPath/XDM bridge primitives (Task 2.2)


def test_declared_function_name_collision_keeps_context_overrides() -> None:
    """A declared ``my:doc`` must not replace the ``fn:doc`` override token.

    elementpath moves a colliding built-in to its expanded symbol and leaves a
    proxy where the override used to resolve.  Reading ``nargs`` from the proxy
    aborted every evaluation of the stylesheet.  W3C
    ``error/error-XPDY0002a`` declares ``f:doc`` and still needs ``fn:doc``'s
    override installed.
    """
    collision = stylesheet(
        """
        <xsl:function name="my:doc"><xsl:sequence select="'mine'"/></xsl:function>
        <xsl:template match="/">
          <out><xsl:value-of select="my:doc()"/></out>
        </xsl:template>
        """
    )
    assert transform(collision, b"<doc/>").principal[0].string_value == "mine"

    denied = stylesheet(
        """
        <xsl:function name="my:doc"><xsl:sequence select="'mine'"/></xsl:function>
        <xsl:template match="/">
          <out><xsl:value-of select="document('http://example.invalid/x.xml')"/></out>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(denied, b"<doc/>")) == "FODC0002"

    wrong_arity = stylesheet(
        """
        <xsl:function name="my:doc"><xsl:sequence select="'mine'"/></xsl:function>
        <xsl:template match="/">
          <out><xsl:value-of select="my:doc(1)"/></out>
        </xsl:template>
        """
    )
    assert error_code(lambda: transform(wrong_arity, b"<doc/>")) == "XPST0017"


def test_transform_output_casts_its_native_node_value(tmp_path: Path) -> None:
    """``xs:integer(transform(...)?output)`` casts the result node.

    The lookup expression is the constructor's argument, not a partial
    application placeholder, so the result is an ``xs:integer``.  W3C
    ``fn/transform/transform-002`` has the same shape.
    """
    nested = tmp_path / "nested.xsl"
    nested.write_text(
        stylesheet(
            """
            <xsl:template name="main"><xsl:value-of select="42"/></xsl:template>
            """
        ).decode(),
        encoding="utf-8",
    )
    source = """
        <xsl:template name="main">
          <xsl:sequence select="xs:integer(
              transform(map{'stylesheet-location': 'nested.xsl',
                            'initial-template': 'main'})?output)"/>
        </xsl:template>
        """
    compiled = _compiled_stylesheet(tmp_path, source)
    assert compiled.transform(initial_template="main").principal == (XdmAtomic.integer(42),)


def test_function_items_receive_nodes_and_mixed_atomic_sequences() -> None:
    """A function item's arguments are atomized through the XDM bridge.

    ``HostFunctionToken`` converted every elementpath argument with
    ``as_xdm``, which rejects a grounded node adapter.  W3C
    ``higher-order-functions/higher-order-functions-037`` calls declared,
    built-in, inline, and partial function items with an attribute node.
    """
    atomized = stylesheet(
        """
        <xsl:function name="local:lower-case" as="xs:string">
          <xsl:param name="x" as="xs:string"/>
          <xsl:sequence select="concat('''', lower-case($x), '''')"/>
        </xsl:function>
        <xsl:function name="local:ops" as="(function(xs:string) as xs:string)*">
          <xsl:sequence select="(
              upper-case#1,
              local:lower-case#1,
              function($x){translate($x, 'e', 'i')},
              substring-before(?, ' '))"/>
        </xsl:function>
        <xsl:template name="main">
          <out>
            <xsl:variable name="a" as="element()"><a name="Michael Kay"/></xsl:variable>
            <xsl:value-of select="for $f in local:ops() return $f($a/@name)"
                          separator="~"/>
          </out>
        </xsl:template>
        """,
        namespaces={"local": "urn:local"},
    )
    result = transform(atomized, initial_template="main")
    assert result.principal[0].string_value == "MICHAEL KAY~'michael kay'~Michail Kay~Michael"

    mixed = stylesheet(
        """
        <xsl:function name="my:join" as="xs:string">
          <xsl:param name="items" as="item()*"/>
          <xsl:sequence select="string-join(for $i in $items return string($i), '|')"/>
        </xsl:function>
        <xsl:template name="main">
          <xsl:sequence select="my:join#1((/doc/@a, 'x', /doc/b))"/>
        </xsl:template>
        """
    )
    result = transform(mixed, b'<doc a="1"><b>2</b></doc>', initial_template="main")
    assert result.principal == (XdmAtomic.string("1|x|2"),)


def test_inline_function_items_keep_their_declared_types() -> None:
    body = stylesheet(
        '<xsl:template name="main"><xsl:sequence '
        "select=\"function($m as map(*)){ '' }\"/></xsl:template>"
    )
    (function,) = transform(body, initial_template="main").principal
    declared = function.declared_types
    assert declared is not None
    assert declared.parameters[0].type_name == "map(*)"
    assert declared.return_type is not None
    assert declared.return_type.type_name == "item()"


def test_xpath_engine_preserves_inline_declared_types() -> None:
    engine = XPathEngine("3.1")
    compiled = engine.compile(
        "function($s as xs:string) as xs:string { $s }",
        XPathStaticContext(),
    )
    (function,) = engine.evaluate(compiled, ExpressionEnvironment())
    declared = function.declared_types
    assert declared is not None
    assert declared.parameters[0].type_name == "{http://www.w3.org/2001/XMLSchema}string"
    assert declared.return_type is not None
    assert declared.return_type.type_name == "{http://www.w3.org/2001/XMLSchema}string"


@pytest.mark.parametrize(
    ("declared", "normalized"),
    [
        ("xs:anyType", "item()"),
        ("xs:anyType?", "item()?"),
        ("xs:anyType*", "item()*"),
        ("xs:anyType+", "item()+"),
    ],
)
def test_normalize_anytype_arguments_preserves_occurrence(declared: str, normalized: str) -> None:
    from pyxsd.xpath.engine import _normalize_anytype_arguments

    class Token:
        sequence_types: list[str] | None = None

    absent = Token()
    _normalize_anytype_arguments(absent)
    present = Token()
    present.sequence_types = [declared, "xs:string"]
    _normalize_anytype_arguments(present)
    assert present.sequence_types == [normalized, "xs:string"]


def test_temporal_map_updates_distinguish_timezone_presence() -> None:
    source = _stylesheet(
        """
        <xsl:variable name="Z" select="xs:dateTime('2020-01-02T03:04:05Z')"/>
        <xsl:variable name="A" select="xs:dateTime('2020-01-02T03:04:05')"/>
        <xsl:template name="main">
          <out>
            <xsl:variable name="M" select="map{$A: 1, $Z: 1}"/>
            <a>{map:size($M)}</a>
            <xsl:variable name="M" select="map:put($M, $A, 2)"/>
            <b>{map:size($M)}:{map:get($M, $A)}</b>
            <xsl:variable name="M" select="map:put($M, $Z, 2)"/>
            <c>{map:size($M)}:{map:get($M, $Z)}</c>
            <xsl:variable name="M" select="map:remove($M, $A)"/>
            <d>{map:size($M)}:{map:get($M, $A)}</d>
            <xsl:variable name="M" select="map:remove($M, $Z)"/>
            <e>{map:size($M)}:{map:get($M, $Z)}</e>
            <f>{map:size(map:remove(map{$A: 1, $Z: 1}, ()))}</f>
          </out>
        </xsl:template>
        """,
        namespaces={"map": "http://www.w3.org/2005/xpath-functions/map"},
        attributes=' expand-text="true" exclude-result-prefixes="map xs"',
    )

    serialized = transform(source, initial_template="main").serialize()
    for expected in (
        "<a>2</a>",
        "<b>2:2</b>",
        "<c>2:2</c>",
        "<d>1:</d>",
        "<e>0:</e>",
        "<f>2</f>",
    ):
        assert expected in serialized


@pytest.mark.parametrize(
    "expression",
    [
        "map:put((), 'a', 1)",
        "map:put('not-a-map', 'a', 1)",
        "map:put(map {}, (), 1)",
        "map:put(map {}, ('a', 'b'), 1)",
        "map:put(map {}, map {}, 1)",
        "map:remove((), 'a')",
        "map:remove('not-a-map', 'a')",
        "map:remove(map {}, map {})",
    ],
)
def test_map_update_functions_validate_their_operands(expression: str) -> None:
    source = _stylesheet(
        f'<xsl:template name="main"><xsl:value-of select="{expression}"/></xsl:template>',
        namespaces={"map": "http://www.w3.org/2005/xpath-functions/map"},
    )
    assert error_code(lambda: transform(source, initial_template="main")) == "XPTY0004"


def test_map_updates_atomize_node_keys() -> None:
    source = _stylesheet(
        """<xsl:template name="main">
        <xsl:variable name="M" select="map:put(map {}, /doc/PUBLISHER, 1)"/>
        <xsl:value-of select="map:size($M) || ':' || map:get($M, 'key')"/>
        </xsl:template>""",
        namespaces={"map": "http://www.w3.org/2005/xpath-functions/map"},
    )
    result = transform(
        source,
        b"<doc><PUBLISHER>key</PUBLISHER></doc>",
        initial_template="main",
    )
    assert result.principal[0].string_value == "1:1"


def test_map_remove_accepts_multiple_keys() -> None:
    source = _stylesheet(
        """<xsl:template name="main"><xsl:value-of
        select="map:size(map:remove(map {'a': 1, 'b': 2}, ('a', 'b')))"
        /></xsl:template>""",
        namespaces={"map": "http://www.w3.org/2005/xpath-functions/map"},
    )
    assert transform(source, initial_template="main").principal[0].string_value == "0"
