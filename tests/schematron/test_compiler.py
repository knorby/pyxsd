"""Semantic compilation of an expanded Schematron source schema.

Compilation is a static phase: it validates identifiers, references, variable
visibility, namespaces, query bindings, and edition gates, then compiles every
query through the internal XSLT expression host.  The result is an immutable
:class:`~pyxsd.schematron.ir.CompiledSchema` that carries only definitions and
host handles.  A malformed or unsupported schema raises a compile error, and an
exhausted budget raises a limit error; neither is an instance verdict.
"""

from __future__ import annotations

import io
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from pyxsd.locations import PathStep
from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicy, ResourcePolicyError
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.errors import SchematronCompileError, SchematronLimitError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import (
    ASSERT_NAME,
    LET_NAME,
    LIBRARY_NAME,
    PARAM_NAME,
    PATTERN_NAME,
    PHASE_NAME,
    RULE_NAME,
    RULES_NAME,
    SCHEMATRON_NS,
    CompiledCheck,
    CompiledDiagnostic,
    CompiledLet,
    CompiledMarkup,
    CompiledMetadata,
    CompiledName,
    CompiledParameter,
    CompiledPattern,
    CompiledProperty,
    CompiledSchema,
    CompiledTemplateText,
    CompiledText,
    CompiledValueOf,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import SchematronCompileLimits
from pyxsd.schematron.resources import load_schema_source, resolve_resources
from pyxsd.schematron.schema import SchematronSchema
from pyxsd.xslt.errors import XsltStaticError
from pyxsd.xslt.expression_host import (
    HostedAttributeValueTemplate,
    HostedExpression,
    HostedPattern,
    HostedSequenceType,
    HostedTextValueTemplate,
    XsltExpressionHost,
)

NS = SCHEMATRON_NS
XSL_NS = "http://www.w3.org/1999/XSL/Transform"
XSL = f"{{{XSL_NS}}}"

BASIC = """
  <s:pattern id="p">
    <s:rule context="/">
      <s:assert test="true()">ok</s:assert>
    </s:rule>
  </s:pattern>
"""


def _document(body: str, *, attrs: str = "") -> str:
    return (
        f'<s:schema xmlns:s="{NS}" xmlns:e="urn:example" '
        f'xmlns:xsl="{XSL_NS}" {attrs}>{body}</s:schema>'
    )


def _source(body: str = BASIC, *, attrs: str = "") -> SourceSchema:
    return load_schema_source(io.StringIO(_document(body, attrs=attrs)))


def _expand(body: str = BASIC, *, attrs: str = "") -> SourceSchema:
    return expand_abstract(_source(body, attrs=attrs))


def _compile(
    body: str = BASIC,
    *,
    attrs: str = "",
    query_binding: str | None = None,
    limits: SchematronCompileLimits | None = None,
) -> CompiledSchema:
    return compile_expanded(
        _expand(body, attrs=attrs),
        query_binding=query_binding,
        limits=limits,
    )


def _walk(wrapper: SourceElement):
    yield wrapper
    for child in wrapper.children:
        yield from _walk(child)


def _element(root: SourceElement, name: str, **attributes: str) -> SourceElement:
    matches = [
        wrapper
        for wrapper in _walk(root)
        if wrapper.element.name == name
        and all(wrapper.attribute(key) == value for key, value in attributes.items())
    ]
    assert len(matches) == 1, f"expected one {name} with {attributes}, got {len(matches)}"
    return matches[0]


def _resolved_schema(path: Path) -> SourceSchema:
    """Load and resource-close one schema without abstract expansion."""
    return resolve_resources(load_schema_source(path))


def _replace_wrapper(
    wrapper: SourceElement, target: SourceElement, replacement: SourceElement
) -> SourceElement:
    """Rebuild a source tree with one wrapper replaced."""
    if wrapper is target:
        return replacement
    return replace(
        wrapper,
        children=tuple(_replace_wrapper(child, target, replacement) for child in wrapper.children),
    )


def _children_of_type(part_type: type, parts: tuple[object, ...]) -> list[object]:
    return [part for part in parts if isinstance(part, part_type)]


# -- query binding and edition ------------------------------------------------


def test_omitted_query_binding_uses_the_standard_xslt_default() -> None:
    compiled = _compile()

    assert compiled.query_binding == "xslt"
    assert compiled.xslt_version == "1.0"
    assert isinstance(compiled.host, XsltExpressionHost)
    assert compiled.host.version == "1.0"


@pytest.mark.parametrize(
    ("binding", "version"),
    [
        ("xslt", "1.0"),
        ("xslt2", "2.0"),
        ("xslt3", "3.0"),
        ("XSLT2", "2.0"),
    ],
)
def test_query_binding_selects_the_xslt_version(binding: str, version: str) -> None:
    compiled = _compile(attrs=f'queryBinding="{binding}"')

    assert compiled.query_binding == binding.lower()
    assert compiled.xslt_version == version
    assert compiled.host.version == version


def test_explicit_query_binding_overrides_the_schema_declaration() -> None:
    compiled = _compile(attrs='queryBinding="xslt2"', query_binding="xslt3")

    assert compiled.query_binding == "xslt3"
    assert compiled.xslt_version == "3.0"


def test_binding_controls_the_expression_grammar() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="matches('abc', 'b')">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')
    check = compiled.patterns[0].rules[0].checks[0]
    assert isinstance(check.test, HostedExpression)

    with pytest.raises(SchematronCompileError):
        _compile(body)


@pytest.mark.parametrize(
    "binding", ["xpath", "xpath2", "xquery", "xquery3", "xquery31", "stx", "exslt"]
)
def test_known_but_unsupported_bindings_fail_without_fallback(binding: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(attrs=f'queryBinding="{binding}"')

    assert binding in str(info.value)
    assert "not supported" in str(info.value)


def test_unknown_query_binding_fails_without_fallback() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(attrs='queryBinding="made-up"')

    assert "made-up" in str(info.value)
    assert "unknown" in str(info.value)


def test_empty_query_binding_fails() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(attrs='queryBinding="   "')

    assert "queryBinding" in str(info.value)


def test_declared_2025_edition_is_accepted() -> None:
    compiled = _compile(attrs='schematronEdition="2025"')

    assert compiled.query_binding == "xslt"
    assert compiled.schematronEdition == "2025"


def test_schematron_edition_is_absent_or_round_trips() -> None:
    assert _compile().schematronEdition is None
    assert _compile(attrs='schematronEdition="2025"').schematronEdition == "2025"
    assert _compile(attrs='schematronEdition="  2025  "').schematronEdition == "2025"


def test_schematron_edition_is_read_through_effective_attribute_overlays() -> None:
    source = _source(BASIC)
    assert source.root.element.attribute("schematronEdition") is None
    overlaid = SourceSchema(
        root=replace(source.root, attribute_overrides={"schematronEdition": "2025"}),
        resources=source.resources,
    )

    compiled = compile_expanded(expand_abstract(overlaid))

    assert compiled.schematronEdition == "2025"


def test_unknown_schematron_edition_is_rejected() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(attrs='schematronEdition="2016"')

    assert "edition" in str(info.value)
    assert "2016" in str(info.value)


def test_a_library_root_is_not_a_standalone_validation_schema() -> None:
    source = f"""<s:library xmlns:s="{NS}">
      <s:pattern id="p">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    </s:library>"""

    with pytest.raises(SchematronCompileError) as info:
        SchematronSchema.compile(io.StringIO(source))

    error = info.value
    assert "library" in str(error)
    assert "standalone validation schema" in str(error)
    assert error.location is not None
    assert error.location.path == (PathStep(LIBRARY_NAME, 1),)


def test_public_library_rejection_precedes_dependency_resolution(tmp_path: Path) -> None:
    library = tmp_path / "library.sch"
    library.write_text(
        f'<s:library xmlns:s="{NS}">'
        '<s:include href="absent.sch"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:extends rule="missing"/>'
        "</s:rule></s:pattern></s:library>",
        encoding="utf-8",
    )
    policy = _ModulePolicy("absent.sch")

    with pytest.raises(SchematronCompileError) as info:
        SchematronSchema.compile(str(library), resource_policy=policy)

    error = info.value
    assert "standalone validation schema" in str(error)
    assert "could not be opened" not in str(error)
    assert "abstract rule" not in str(error)
    assert error.location is not None
    assert error.location.path == (PathStep(LIBRARY_NAME, 1),)
    assert policy.reads == [(str(library), None, "schema")]


# -- namespaces ---------------------------------------------------------------


def test_sch_ns_prefixes_reach_compiled_expressions() -> None:
    body = """
      <s:ns prefix="x" uri="urn:x"/>
      <s:pattern id="p">
        <s:rule context="x:item">
          <s:assert test="x:item/@id">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert dict(compiled.namespaces) == {"x": "urn:x"}
    rule = compiled.patterns[0].rules[0]
    assert isinstance(rule.context, HostedPattern)
    assert isinstance(rule.checks[0].test, HostedExpression)


def test_duplicate_namespace_prefix_declarations_fail() -> None:
    body = """
      <s:ns prefix="x" uri="urn:x"/>
      <s:ns prefix="x" uri="urn:y"/>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)
    assert "x" in str(info.value)


@pytest.mark.parametrize("prefix", ["xml", "xmlns", "xsl", "xs", "fn"])
def test_reserved_namespace_prefixes_fail(prefix: str) -> None:
    body = f'<s:ns prefix="{prefix}" uri="urn:x"/>'

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "reserved" in str(info.value)
    assert prefix in str(info.value)


@pytest.mark.parametrize("prefix", ["", "has:colon", "1bad"])
def test_invalid_namespace_prefixes_fail(prefix: str) -> None:
    body = f'<s:ns prefix="{prefix}" uri="urn:x"/>'

    with pytest.raises(SchematronCompileError):
        _compile(body)


def test_namespace_declaration_requires_a_uri() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile('<s:ns prefix="x"/>')

    assert "uri" in str(info.value)


def test_unbound_prefix_is_a_static_compile_error_with_origin() -> None:
    body = """
      <s:pattern>
        <s:rule context="missing:item">
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """
    source = _expand(body)
    rule = _element(source.root, RULE_NAME)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert info.value.location == rule.origin
    assert isinstance(info.value.__cause__, XsltStaticError)


# -- foreign XSLT declarations ------------------------------------------------


def test_top_level_xsl_key_reaches_the_host() -> None:
    body = """
      <xsl:key name="by-id" match="item" use="@id"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="key('by-id', 'a')">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_default_xslt_binding_accepts_an_xsl_key() -> None:
    body = """
      <xsl:key name="by-id" match="item" use="@id"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="key('by-id', 'a')">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert compiled.xslt_version == "1.0"
    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_top_level_xsl_function_reaches_the_host() -> None:
    body = """
      <xsl:function name="fnx:twice" xmlns:fnx="urn:fnx">
        <xsl:param name="value"/>
        <xsl:sequence select="$value * 2"/>
      </xsl:function>
      <s:ns prefix="fnx" uri="urn:fnx"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="fnx:twice(1) = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_host_prefix_may_be_redeclared_for_the_host_uri() -> None:
    body = """
      <s:ns prefix="xs" uri="http://www.w3.org/2001/XMLSchema"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="xs:integer('1') = 1">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_sch_ns_prefix_is_available_to_embedded_xsl_function() -> None:
    body = """
      <xsl:function name="xr:check" as="xs:boolean">
        <xsl:param name="value" as="xs:string"/>
        <xsl:sequence select="$value != ''"/>
      </xsl:function>
      <s:ns prefix="xr" uri="xrechnung"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="xr:check('x')">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_rule_less_pattern_lets_reach_embedded_xsl_function() -> None:
    body = """
      <s:pattern id="variables">
        <s:title>Global variables</s:title>
        <s:let name="GREETING" value="'hello'" as="xs:string"/>
        <s:let name="OTHER" value="'other'"/>
        <s:let name="TEXTONLY">text only</s:let>
      </s:pattern>
      <xsl:function name="xr:greet" as="xs:string">
        <xsl:sequence select="$GREETING"/>
      </xsl:function>
      <s:ns prefix="xr" uri="xrechnung"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="xr:greet() = 'hello'">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    schema = SchematronSchema.compile(io.StringIO(_document(body, attrs='queryBinding="xslt2"')))

    assert schema.validate(b"<root/>").is_valid


def test_rule_less_pattern_let_may_reference_a_schema_scope_let() -> None:
    body = """
      <s:let name="BASE" value="'a'"/>
      <s:pattern id="variables">
        <s:let name="DERIVED" value="concat($BASE, 'b')"/>
      </s:pattern>
      <xsl:function name="xr:derived" as="xs:string">
        <xsl:sequence select="$DERIVED"/>
      </xsl:function>
      <s:ns prefix="xr" uri="xrechnung"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="xr:derived() = 'ab'">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    schema = SchematronSchema.compile(io.StringIO(_document(body, attrs='queryBinding="xslt2"')))

    assert schema.validate(b"<root/>").is_valid


def test_conflicting_rule_less_pattern_lets_are_not_hoisted() -> None:
    body = """
      <s:pattern id="variables-a">
        <s:let name="GREETING" value="'hello'"/>
      </s:pattern>
      <s:pattern id="variables-b">
        <s:let name="GREETING" value="'bye'"/>
      </s:pattern>
      <s:pattern id="variables-c">
        <s:let name="GREETING" value="'hello'"/>
      </s:pattern>
      <xsl:function name="xr:greet" as="xs:string">
        <xsl:sequence select="$GREETING"/>
      </xsl:function>
      <s:ns prefix="xr" uri="xrechnung"/>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="xr:greet() = 'hello'">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="invalid top-level XSLT declaration"):
        _compile(body, attrs='queryBinding="xslt2"')


def test_unsupported_top_level_xsl_declaration_reports_its_origin() -> None:
    body = """
      <xsl:attribute-set name="out"/>
      <s:pattern>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """
    source = _expand(body)
    declaration = _element(source.root, f"{XSL}attribute-set")

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert info.value.location == declaration.origin
    assert isinstance(info.value.__cause__, XsltStaticError)
    assert "attribute-set" in str(info.value)


def test_2025_top_level_xsl_declarations_reach_the_host() -> None:
    body = """
      <xsl:template match="/"><out/></xsl:template>
      <xsl:import-schema>
        <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
          <xs:element name="amount" type="xs:decimal"/>
        </xs:schema>
      </xsl:import-schema>
      <xsl:accumulator name="a:count" as="xs:integer" initial-value="0"
          xmlns:a="urn:a" xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xsl:accumulator-rule match="item" select="$value + 1"/>
      </xsl:accumulator>
      <s:pattern>
        <s:rule context="/">
          <s:assert test="accumulator-after('a:count') = 0">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt3"')

    assert compiled.xslt_version == "3.0"
    assert isinstance(compiled.patterns[0].rules[0].checks[0].test, HostedExpression)


def test_2025_top_level_xsl_declarations_follow_the_query_binding() -> None:
    accumulator = """
      <xsl:accumulator name="a:count" as="xs:integer" initial-value="0"
          xmlns:a="urn:a" xmlns:xs="http://www.w3.org/2001/XMLSchema">
        <xsl:accumulator-rule match="item" select="$value + 1"/>
      </xsl:accumulator>
    """
    source = _expand(accumulator + BASIC, attrs='queryBinding="xslt2"')
    declaration = _element(source.root, f"{XSL}accumulator")

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    # The host's own XTSE0010 and the declaration's occurrence survive.
    assert info.value.location == declaration.origin
    assert isinstance(info.value.__cause__, XsltStaticError)
    assert info.value.__cause__.code == "XTSE0010"


class _ModulePolicy:
    """Serve local files, refusing a read that is denied or over the byte budget."""

    def __init__(self, *denied: str, max_bytes: int | None = None) -> None:
        self.denied = denied
        self.max_bytes = max_bytes
        self.reads: list[tuple[str, str | None, str]] = []
        self.parses: list[str] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        if any(token in source for token in self.denied):
            raise ResourcePolicyError(f"{source} is not an authorized module")
        content = Path(source).read_bytes()
        if self.max_bytes is not None and len(content) > self.max_bytes:
            raise ResourcePolicyError(f"{source} exceeds max_bytes={self.max_bytes}")
        return ResourceData(source, content)

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        self.parses.append(data.source_id)
        return parse_with_namespaces(io.BytesIO(data.content), context)


def _module_schema(
    directory: Path,
    declaration: str,
    *,
    attrs: str = "",
    resource_policy: ResourcePolicy | None = None,
) -> SourceSchema:
    path = directory / "root.sch"
    path.write_text(
        _document(
            f"{declaration}"
            "<s:pattern id='p'><s:rule context='/'><s:assert test='true()'>ok</s:assert>"
            "</s:rule></s:pattern>",
            attrs=attrs,
        ),
        encoding="utf-8",
    )
    loaded = load_schema_source(path, resource_policy=resource_policy)
    return expand_abstract(resolve_resources(loaded))


def test_a_denied_imported_module_keeps_the_resource_policy_error(tmp_path: Path) -> None:
    (tmp_path / "lib.xsl").write_text(
        f'<xsl:stylesheet xmlns:xsl="{XSL_NS}" version="1.0"/>', encoding="utf-8"
    )
    source = _module_schema(tmp_path, '<xsl:include href="lib.xsl"/>')
    policy = _ModulePolicy("lib.xsl")

    with pytest.raises(ResourcePolicyError, match="not an authorized module") as caught:
        compile_expanded(source, resource_policy=policy)

    # The policy's own exception, with its own message and no wrapper chain.
    assert type(caught.value) is ResourcePolicyError
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not isinstance(caught.value, SchematronCompileError)


@pytest.mark.parametrize("with_policy", [False, True], ids=["no-policy", "policy"])
@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ('<xsl:include href="lib.xsl"/>', "needs a base URI"),
        ('<xsl:include href=""/>', "must not be empty"),
    ],
    ids=["relative-without-base", "empty-href"],
)
def test_an_unusable_module_reference_stays_a_compile_error(
    declaration: str, message: str, with_policy: bool
) -> None:
    """The loader's own reference errors are static errors, not policy denials."""
    # An anonymous stream has no base URI, so a relative module reference
    # cannot resolve whatever a policy would say about it.
    document = _document(
        f"{declaration}"
        "<s:pattern id='p'><s:rule context='/'><s:assert test='true()'>ok</s:assert>"
        "</s:rule></s:pattern>"
    )
    source = expand_abstract(resolve_resources(load_schema_source(io.StringIO(document))))
    policy = _ModulePolicy()

    with pytest.raises(SchematronCompileError, match=message) as caught:
        compile_expanded(source, resource_policy=policy if with_policy else None)

    assert isinstance(caught.value.__cause__, XsltStaticError)
    # No module read was ever attempted, so no policy was consulted.
    assert policy.reads == []


def test_an_imported_schema_uses_the_host_policy_parser(tmp_path: Path) -> None:
    """An imported schema keeps the parser the root document was parsed with."""
    padding = "padding " * 40
    (tmp_path / "types.xsd").write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:types">'
        f"<xs:annotation><xs:documentation>{padding}</xs:documentation></xs:annotation>"
        '<xs:element name="amount" type="xs:decimal"/>'
        "</xs:schema>",
        encoding="utf-8",
    )
    (tmp_path / "lib.xsl").write_text(
        f'<xsl:stylesheet xmlns:xsl="{XSL_NS}" version="2.0">'
        '<xsl:import-schema namespace="urn:types" schema-location="types.xsd"/>'
        "</xsl:stylesheet>",
        encoding="utf-8",
    )
    policy = _ModulePolicy()
    source = _module_schema(
        tmp_path,
        '<xsl:include href="lib.xsl"/>',
        attrs='queryBinding="xslt2"',
        resource_policy=policy,
    )

    compiled = compile_expanded(source, resource_policy=policy)

    assert compiled.xslt_version == "2.0"
    # The root and the imported schema both reach the policy's parser; the
    # schema is not silently reparsed by the default parser.
    assert policy.parses == [str(tmp_path / "root.sch"), str(tmp_path / "types.xsd")]
    assert [purpose for _, _, purpose in policy.reads] == ["schema"] * 3

    # Authorization and the byte budget still decide the imported schema's read.
    with pytest.raises(ResourcePolicyError, match="not an authorized module"):
        compile_expanded(source, resource_policy=_ModulePolicy("types.xsd"))

    xsd_size = (tmp_path / "types.xsd").stat().st_size
    assert (tmp_path / "root.sch").stat().st_size < xsd_size
    assert (tmp_path / "lib.xsl").stat().st_size < xsd_size
    with pytest.raises(ResourcePolicyError, match="max_bytes"):
        compile_expanded(source, resource_policy=_ModulePolicy(max_bytes=xsd_size - 1))


def test_xpath_binding_is_rejected_before_xslt_declaration_handling() -> None:
    body = """
      <xsl:key name="by-id" match="item" use="@id"/>
      <s:pattern>
        <s:rule context="/"><s:assert test="key('by-id', 'a')">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xpath"')

    assert "xpath" in str(info.value)
    assert "not supported" in str(info.value)
    assert "template" not in str(info.value)


def test_foreign_top_level_elements_are_ignored() -> None:
    body = """
      <e:annotation>not Schematron</e:annotation>
      <s:pattern>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert len(compiled.patterns) == 1


# -- phases -------------------------------------------------------------------


def _two_patterns() -> str:
    return """
      <s:pattern id="p1">
        <s:rule context="/"><s:assert test="true()">one</s:assert></s:rule>
      </s:pattern>
      <s:pattern id="p2">
        <s:rule context="/"><s:assert test="true()">two</s:assert></s:rule>
      </s:pattern>
    """


def test_named_phase_preserves_lexical_pattern_order() -> None:
    body = """
      <s:phase id="ph">
        <s:active pattern="p2"/>
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    compiled = _compile(body)

    assert tuple(compiled.phases) == ("ph",)
    assert compiled.phases["ph"].patterns == ("p1", "p2")


def test_duplicate_active_references_are_deduplicated() -> None:
    body = """
      <s:phase id="ph">
        <s:active pattern="p1"/>
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    compiled = _compile(body)

    assert compiled.phases["ph"].patterns == ("p1",)


def test_default_phase_is_exposed_and_validated() -> None:
    body = """
      <s:phase id="ph">
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    compiled = _compile(body, attrs='defaultPhase="ph"')

    assert compiled.default_phase == "ph"
    assert _compile(_two_patterns()).default_phase is None


@pytest.mark.parametrize("identifier", ["#ALL", "#DEFAULT"])
def test_reserved_phase_names_fail(identifier: str) -> None:
    body = f'<s:phase id="{identifier}"><s:active pattern="p"/></s:phase>' + BASIC

    with pytest.raises(SchematronCompileError):
        _compile(body)


def test_dangling_default_phase_fails() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(_two_patterns(), attrs='defaultPhase="missing"')

    assert "missing" in str(info.value)
    assert "defaultPhase" in str(info.value)


def test_dangling_active_pattern_fails() -> None:
    body = """
      <s:phase id="ph"><s:active pattern="missing"/></s:phase>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "missing" in str(info.value)
    assert "active" in str(info.value)


def test_active_requires_a_pattern_reference() -> None:
    body = """
      <s:phase id="ph"><s:active/></s:phase>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "pattern" in str(info.value)


def test_duplicate_phase_ids_fail() -> None:
    body = """
      <s:phase id="ph"><s:active pattern="p1"/></s:phase>
      <s:phase id="ph"><s:active pattern="p2"/></s:phase>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)


def test_phase_requires_an_id() -> None:
    body = """
      <s:phase><s:active pattern="p1"/></s:phase>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "id" in str(info.value)


def test_phase_when_and_from_compile_as_hosted_expressions() -> None:
    body = """
      <s:let name="mode" value="/*/@mode"/>
      <s:phase id="ph" when="$mode = 'on'" from="/root/a">
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    phase = compiled.phases["ph"]
    assert isinstance(phase.when, HostedExpression)
    assert phase.when.source == "$mode = 'on'"
    assert isinstance(phase.from_, HostedExpression)
    assert phase.from_.source == "/root/a"
    assert phase.origin is not None
    assert phase.when is not phase.from_


def test_phase_without_dynamic_attributes_compiles_none() -> None:
    compiled = _compile('<s:phase id="ph"><s:active pattern="p1"/></s:phase>' + _two_patterns())

    phase = compiled.phases["ph"]
    assert phase.when is None
    assert phase.from_ is None


def test_phase_when_and_from_see_parameters_and_preceding_root_lets() -> None:
    body = """
      <s:param name="mode" value="'a'"/>
      <s:let name="early" value="$mode"/>
      <s:phase id="ph" when="$early = 'a' and $mode = 'a'" from="/root/a[@id = $early]">
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    phase = compiled.phases["ph"]
    assert isinstance(phase.when, HostedExpression)
    assert isinstance(phase.from_, HostedExpression)


@pytest.mark.parametrize("expression", ["$phase_only", "$pattern_only", "$rule_only"])
def test_phase_when_does_not_see_phase_pattern_or_rule_lets(expression: str) -> None:
    body = f"""
      <s:pattern id="p1">
        <s:let name="pattern_only" value="'p'"/>
        <s:rule context="/">
          <s:let name="rule_only" value="'r'"/>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
      <s:phase id="ph" when="{expression} = 'x'">
        <s:let name="phase_only" value="'x'"/>
        <s:active pattern="p1"/>
      </s:phase>
      <s:pattern id="p2">
        <s:rule context="/"><s:assert test="true()">two</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert expression in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PHASE_NAME, 1)


def test_phase_when_and_from_see_root_lets_declared_after_the_phase() -> None:
    body = """
      <s:phase id="ph" when="$late = 'x'" from="/root/a[@id = $late]">
        <s:active pattern="p1"/>
      </s:phase>
      <s:let name="late" value="'x'"/>
    """ + _two_patterns()

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    phase = compiled.phases["ph"]
    assert isinstance(phase.when, HostedExpression)
    assert isinstance(phase.from_, HostedExpression)


def test_duplicate_root_lets_still_fail_before_phase_scoping() -> None:
    body = """
      <s:let name="dup" value="'one'"/>
      <s:phase id="ph" when="$dup = 'one'"><s:active pattern="p1"/></s:phase>
      <s:let name="dup" value="'two'"/>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError, match="duplicate variable") as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert info.value.location is not None
    assert info.value.location.path[-1].name == LET_NAME


@pytest.mark.parametrize(("attribute", "value"), [("when", "("), ("from", "1 +")])
def test_invalid_phase_dynamic_expression_is_a_compile_error(attribute: str, value: str) -> None:
    body = f"""
      <s:phase id="ph" {attribute}="{value}">
        <s:active pattern="p1"/>
      </s:phase>
    """ + _two_patterns()

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert attribute in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PHASE_NAME, 1)


# -- identifiers and references -----------------------------------------------


def test_duplicate_ids_fail() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert id="same" test="true()">one</s:assert>
          <s:assert id="same" test="true()">two</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)
    assert "same" in str(info.value)


def test_ids_reused_by_abstract_expansion_are_not_duplicates() -> None:
    body = """
      <s:pattern id="p">
        <s:rule abstract="true" id="base">
          <s:assert id="shared" test="@id">ok</s:assert>
        </s:rule>
        <s:rule context="item"><s:extends rule="base"/></s:rule>
        <s:rule context="other"><s:extends rule="base"/></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    rules = compiled.patterns[0].rules
    assert [rule.checks[0].id for rule in rules] == ["shared", "shared"]


def test_schema_id_is_registered_and_validated() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='id="root"')

    assert len(compiled.patterns) == 1


def test_duplicate_schema_id_fails() -> None:
    body = """
      <s:pattern id="root">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='id="root"')

    assert "duplicate" in str(info.value)


def test_repeated_phase_include_fails_as_a_duplicate(tmp_path: Path) -> None:
    (tmp_path / "phase.sch").write_text(
        f'<s:phase xmlns:s="{NS}" id="ph"><s:active pattern="p"/></s:phase>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        _document('<s:include href="phase.sch"/><s:include href="phase.sch"/>' + BASIC),
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(_resolved_schema(root))

    assert "duplicate" in str(info.value)
    assert "ph" in str(info.value)


def test_repeated_pattern_include_fails_as_a_duplicate(tmp_path: Path) -> None:
    (tmp_path / "pattern.sch").write_text(
        f'<s:pattern xmlns:s="{NS}" id="dup"><s:rule context="/">'
        '<s:assert test="true()">ok</s:assert></s:rule></s:pattern>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        _document('<s:include href="pattern.sch"/><s:include href="pattern.sch"/>'),
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(_resolved_schema(root))

    assert "duplicate" in str(info.value)
    assert "dup" in str(info.value)


def test_repeated_diagnostic_include_fails_as_a_duplicate(tmp_path: Path) -> None:
    (tmp_path / "diagnostic.sch").write_text(
        f'<s:diagnostic xmlns:s="{NS}" id="d">detail</s:diagnostic>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        _document(
            BASIC + "<s:diagnostics>"
            '<s:include href="diagnostic.sch"/>'
            '<s:include href="diagnostic.sch"/>'
            "</s:diagnostics>"
        ),
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(_resolved_schema(root))

    assert "duplicate" in str(info.value)
    assert "'d'" in str(info.value)


def test_repeated_property_include_fails_as_a_duplicate(tmp_path: Path) -> None:
    (tmp_path / "property.sch").write_text(
        f'<s:property xmlns:s="{NS}" id="prop">value</s:property>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        _document(
            BASIC + "<s:properties>"
            '<s:include href="property.sch"/>'
            '<s:include href="property.sch"/>'
            "</s:properties>"
        ),
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(_resolved_schema(root))

    assert "duplicate" in str(info.value)
    assert "prop" in str(info.value)


def test_invalid_id_fails() -> None:
    body = """
      <s:pattern id="has space">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "id" in str(info.value)


def test_valid_diagnostic_and_property_references_are_retained() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()" diagnostics="d1 d2" properties="prop">ok</s:assert>
        </s:rule>
      </s:pattern>
      <s:diagnostics>
        <s:diagnostic id="d1">first</s:diagnostic>
        <s:diagnostic id="d2">second</s:diagnostic>
      </s:diagnostics>
      <s:properties>
        <s:property id="prop">value</s:property>
      </s:properties>
    """

    compiled = _compile(body)

    check = compiled.patterns[0].rules[0].checks[0]
    assert check.diagnostic_ids == ("d1", "d2")
    assert check.property_ids == ("prop",)
    assert isinstance(compiled.diagnostics["d1"], CompiledDiagnostic)
    assert compiled.diagnostics["d2"].id == "d2"
    assert isinstance(compiled.properties["prop"], CompiledProperty)


def test_dangling_diagnostic_reference_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()" diagnostics="missing">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "missing" in str(info.value)
    assert "diagnostic" in str(info.value)


def test_dangling_property_reference_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()" properties="missing">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "missing" in str(info.value)
    assert "property" in str(info.value)


@pytest.mark.parametrize("attribute", ["diagnostics", "properties"])
def test_empty_reference_lists_fail(attribute: str) -> None:
    body = f"""
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()" {attribute}="   ">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert attribute in str(info.value)


def test_duplicate_diagnostics_containers_fail() -> None:
    body = (
        _two_patterns()
        + """
      <s:diagnostics><s:diagnostic id="a">a</s:diagnostic></s:diagnostics>
      <s:diagnostics><s:diagnostic id="b">b</s:diagnostic></s:diagnostics>
    """
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "diagnostics" in str(info.value)


def test_duplicate_properties_containers_fail() -> None:
    body = (
        _two_patterns()
        + """
      <s:properties><s:property id="a">a</s:property></s:properties>
      <s:properties><s:property id="b">b</s:property></s:properties>
    """
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "properties" in str(info.value)


def test_diagnostic_requires_an_id() -> None:
    body = (
        _two_patterns()
        + """
      <s:diagnostics><s:diagnostic>no id</s:diagnostic></s:diagnostics>
    """
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "diagnostic" in str(info.value)


def test_property_requires_an_id() -> None:
    body = (
        _two_patterns()
        + """
      <s:properties><s:property>no id</s:property></s:properties>
    """
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "property" in str(info.value)


def test_missing_rule_context_fails() -> None:
    body = """
      <s:pattern><s:rule><s:assert test="true()">ok</s:assert></s:rule></s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "context" in str(info.value)


def test_missing_check_test_fails() -> None:
    body = """
      <s:pattern><s:rule context="/"><s:assert>ok</s:assert></s:rule></s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "test" in str(info.value)


def test_schema_without_patterns_fails() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile("")

    assert "pattern" in str(info.value)


def test_unresolved_extends_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/"><s:extends rule="missing"/></s:rule>
      </s:pattern>
    """
    source = _source(body)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "extends" in str(info.value)


def test_unresolved_include_fails() -> None:
    body = """
      <s:include href="other.sch"/>
      <s:pattern><s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule></s:pattern>
    """
    source = _source(body)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "include" in str(info.value)


def test_abstract_rule_left_after_expansion_fails() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="a"><s:assert test="true()">ok</s:assert></s:rule>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """
    # Expansion removes abstract rules; a schema that bypasses expansion still
    # reaches the compiler's defensive gate.
    source = _source(body)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "abstract" in str(info.value)


def test_abstract_pattern_left_after_expansion_fails() -> None:
    body = """
      <s:pattern abstract="true" id="a">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """
    source = _source(body)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "abstract" in str(info.value)


def test_unresolved_is_a_pattern_fails() -> None:
    body = """
      <s:pattern is-a="missing" id="p">
        <s:param name="x" value="1"/>
      </s:pattern>
    """
    source = _source(body)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "is-a" in str(info.value)


@pytest.mark.parametrize(
    "body",
    [
        "<s:pattern><s:unknown/></s:pattern>",
        '<s:pattern><s:rule context="/"><s:unknown/></s:rule></s:pattern>',
        '<s:pattern><s:rule context="/"><s:assert test="true()"><s:unknown/></s:assert></s:rule></s:pattern>',
    ],
)
def test_unknown_schematron_elements_fail(body: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "unknown" in str(info.value)


def test_name_is_not_allowed_in_a_diagnostic_message() -> None:
    body = (
        _two_patterns()
        + """
      <s:diagnostics>
        <s:diagnostic id="d"><s:name/></s:diagnostic>
      </s:diagnostics>
    """
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "diagnostic" in str(info.value)
    assert "name" in str(info.value)


# -- variable visibility ------------------------------------------------------


def test_schema_let_is_visible_in_a_rule_test() -> None:
    body = """
      <s:let name="g" value="1"/>
      <s:pattern>
        <s:rule context="/"><s:assert test="$g = 1">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.root_lets] == ["g"]
    assert isinstance(compiled.root_lets[0].value, HostedExpression)


def test_pattern_let_is_visible_in_a_later_pattern() -> None:
    body = """
      <s:pattern id="one">
        <s:let name="foobar" value="1"/>
        <s:rule context="/"><s:assert test="$foobar = 1">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern id="two">
        <s:rule context="/"><s:assert test="$foobar = 1">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.patterns[0].lets] == ["foobar"]
    assert isinstance(compiled.patterns[1].rules[0].checks[0].test, HostedExpression)


def test_phase_let_is_visible_to_a_rule_let() -> None:
    body = """
      <s:phase id="ph">
        <s:let name="phase-var" value="1"/>
        <s:active pattern="p"/>
      </s:phase>
      <s:pattern id="p">
        <s:rule context="*">
          <s:let name="rule-var" value="$phase-var + 1"/>
          <s:assert test="$rule-var = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.phases["ph"].lets] == ["phase-var"]
    assert [let.name for let in compiled.patterns[0].rules[0].lets] == ["rule-var"]


def test_rule_let_can_use_earlier_rule_and_global_lets() -> None:
    body = """
      <s:let name="g" value="1"/>
      <s:pattern>
        <s:let name="p" value="2"/>
        <s:rule context="/">
          <s:let name="a" value="$g + $p"/>
          <s:let name="b" value="$a + 1"/>
          <s:assert test="$b = 4">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.patterns[0].rules[0].lets] == ["a", "b"]


def test_two_rules_may_reuse_the_same_rule_let_name() -> None:
    body = """
      <s:pattern>
        <s:rule context="item">
          <s:let name="v" value="1"/>
          <s:assert test="$v = 1">ok</s:assert>
        </s:rule>
        <s:rule context="other">
          <s:let name="v" value="2"/>
          <s:assert test="$v = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert len(compiled.patterns[0].rules) == 2


def test_duplicate_schema_lets_fail() -> None:
    body = (
        """
      <s:let name="v" value="1"/>
      <s:let name="v" value="2"/>
    """
        + BASIC
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)
    assert "v" in str(info.value)


def test_pattern_let_cannot_shadow_a_schema_let() -> None:
    body = """
      <s:let name="v" value="1"/>
      <s:pattern>
        <s:let name="v" value="2"/>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)


def test_duplicate_pattern_lets_across_patterns_fail() -> None:
    body = """
      <s:pattern id="one">
        <s:let name="v" value="1"/>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern id="two">
        <s:let name="v" value="2"/>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)


def test_rule_let_may_shadow_a_global_let() -> None:
    body = """
      <s:let name="v" value="1"/>
      <s:pattern>
        <s:rule context="/">
          <s:let name="v" value="2"/>
          <s:assert test="$v = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.root_lets] == ["v"]
    assert [let.name for let in compiled.patterns[0].rules[0].lets] == ["v"]
    assert compiled.patterns[0].rules[0].checks[0].test.source == "$v = 2"


def test_duplicate_rule_lets_fail() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:let name="v" value="1"/>
          <s:let name="v" value="2"/>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "duplicate" in str(info.value)


def test_two_phases_may_reuse_a_let_name() -> None:
    body = (
        """
      <s:phase id="a">
        <s:let name="v" value="1"/>
        <s:active pattern="p"/>
      </s:phase>
      <s:phase id="b">
        <s:let name="v" value="2"/>
        <s:active pattern="p"/>
      </s:phase>
    """
        + BASIC
    )

    compiled = _compile(body)

    assert [let.name for let in compiled.phases["a"].lets] == ["v"]
    assert [let.name for let in compiled.phases["b"].lets] == ["v"]


def test_rule_let_may_shadow_a_phase_let() -> None:
    body = """
      <s:phase id="ph">
        <s:let name="v" value="1"/>
        <s:active pattern="p"/>
      </s:phase>
      <s:pattern id="p">
        <s:rule context="/">
          <s:let name="v" value="2"/>
          <s:assert test="$v = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.patterns[0].rules[0].lets] == ["v"]


def test_rule_let_may_shadow_a_pattern_let() -> None:
    body = """
      <s:pattern>
        <s:let name="v" value="1"/>
        <s:rule context="/">
          <s:let name="v" value="2"/>
          <s:assert test="$v = 2">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [let.name for let in compiled.patterns[0].lets] == ["v"]
    assert [let.name for let in compiled.patterns[0].rules[0].lets] == ["v"]


def test_rule_cannot_see_a_later_pattern_let() -> None:
    body = """
      <s:pattern>
        <s:rule context="/"><s:assert test="$later = 1">ok</s:assert></s:rule>
        <s:let name="later" value="1"/>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert isinstance(info.value.__cause__, XsltStaticError)


def test_forward_rule_variable_reference_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="$later = 1">ok</s:assert>
          <s:let name="later" value="1"/>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert isinstance(info.value.__cause__, XsltStaticError)


def test_let_with_element_content_is_preserved_without_an_expression() -> None:
    body = """
      <s:let name="frag"><e:item>text</e:item></s:let>
      <s:pattern>
        <s:rule context="/"><s:assert test="$frag">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    let = compiled.root_lets[0]
    assert let.value is None
    assert len(let.content) == 1
    assert let.content[0].element.name == "{urn:example}item"


def test_let_with_value_and_content_fails() -> None:
    body = (
        """
      <s:let name="frag" value="1"><e:item>text</e:item></s:let>
    """
        + BASIC
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "content" in str(info.value)


def test_let_without_value_or_content_fails() -> None:
    body = '<s:let name="frag"/>' + BASIC

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "value" in str(info.value)


def test_let_name_is_validated() -> None:
    body = '<s:let name="has space" value="1"/>' + BASIC

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "name" in str(info.value)


def test_typed_let_requires_an_xslt2_or_xslt3_query_binding() -> None:
    body = '<s:let name="v" value="1" as="xs:string"/>' + BASIC

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "xslt2" in str(info.value)
    assert "as" in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1].name == LET_NAME


# -- messages -----------------------------------------------------------------


def test_message_value_of_name_and_markup_are_compiled() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()">A <s:value-of select="@id"/> <s:name path="@name"/>
            <s:emph>E</s:emph><s:dir value="rtl">D</s:dir>
            <s:span class="c">S</s:span><e:b>B</e:b>
          </s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    parts = compiled.patterns[0].rules[0].checks[0].message
    value_of = _children_of_type(CompiledValueOf, parts)
    names = _children_of_type(CompiledName, parts)
    markup = _children_of_type(CompiledMarkup, parts)
    assert isinstance(value_of[0].select, HostedExpression)  # type: ignore[union-attr]
    assert isinstance(names[0].path, HostedExpression)  # type: ignore[union-attr]
    assert {part.name for part in markup} >= {
        f"{{{NS}}}emph",
        f"{{{NS}}}dir",
        f"{{{NS}}}span",
        "{urn:example}b",
    }
    assert any(isinstance(part, CompiledText) for part in parts)
    assert any(
        isinstance(part, CompiledMarkup)
        and part.name == f"{{{NS}}}dir"
        and part.attributes == (("value", "rtl"),)
        for part in markup
    )


def test_foreign_markup_is_copied_literally() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()"><e:b><s:value-of select="'v'"/></e:b></s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    markup = _children_of_type(CompiledMarkup, compiled.patterns[0].rules[0].checks[0].message)[0]
    assert markup.name == "{urn:example}b"  # type: ignore[union-attr]
    nested = markup.children[0]  # type: ignore[union-attr]
    assert isinstance(nested, CompiledMarkup)
    assert nested.name == f"{{{NS}}}value-of"
    assert nested.attributes == (("select", "'v'"),)


@pytest.mark.parametrize(
    ("misc", "label"),
    [
        ("<!--comment-->", "comment"),
        ("<?pi data?>", "processing instruction"),
    ],
)
def test_message_comments_and_processing_instructions_are_rejected(misc: str, label: str) -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        f"text {misc}"
        "</s:assert></s:rule></s:pattern>"
    )
    source = _expand(body)
    check = _element(source.root, ASSERT_NAME)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert label in str(info.value)
    assert info.value.location == check.origin


def test_foreign_literal_message_comments_are_rejected_with_origin() -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        "<e:b><!--comment--></e:b>"
        "</s:assert></s:rule></s:pattern>"
    )
    source = _expand(body)
    markup = _element(source.root, "{urn:example}b")

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "comment" in str(info.value)
    assert info.value.location == markup.origin


@pytest.mark.parametrize(
    "content",
    ['<s:name path="."/>', "<e:x/>"],
)
def test_value_of_rejects_element_content(content: str) -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        f'<s:value-of select=".">{content}</s:value-of>'
        "</s:assert></s:rule></s:pattern>"
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "value-of" in str(info.value)
    assert "empty" in str(info.value)


def test_value_of_rejects_non_whitespace_text_content() -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        '<s:value-of select=".">text</s:value-of>'
        "</s:assert></s:rule></s:pattern>"
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "value-of" in str(info.value)
    assert "text" in str(info.value)


@pytest.mark.parametrize(
    "content",
    ['<s:value-of select="."/>', "<e:x/>"],
)
def test_name_rejects_element_content(content: str) -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        f'<s:name path=".">{content}</s:name>'
        "</s:assert></s:rule></s:pattern>"
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "name" in str(info.value)
    assert "empty" in str(info.value)


def test_name_rejects_non_whitespace_text_content() -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        '<s:name path=".">text</s:name>'
        "</s:assert></s:rule></s:pattern>"
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "name" in str(info.value)
    assert "text" in str(info.value)


def test_value_of_and_name_allow_whitespace_content() -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        '<s:value-of select="."> \n </s:value-of>'
        '<s:name path="."> \n </s:name>'
        "</s:assert></s:rule></s:pattern>"
    )

    compiled = _compile(body)

    parts = compiled.patterns[0].rules[0].checks[0].message
    assert len(_children_of_type(CompiledValueOf, parts)) == 1
    assert len(_children_of_type(CompiledName, parts)) == 1


def test_name_without_a_path_compiles_without_an_expression() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:report test="true()"><s:name/></s:report>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    parts = compiled.patterns[0].rules[0].checks[0].message
    name = _children_of_type(CompiledName, parts)[0]
    assert name.path is None  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("name", "markup"),
    [
        (f"{{{NS}}}span", '<s:span class="c" data-x="raw">S</s:span>'),
        ("{urn:example}b", '<e:b class="c" data-x="raw">B</e:b>'),
    ],
)
def test_compiled_markup_uses_effective_overlay_attributes(name: str, markup: str) -> None:
    body = (
        '<s:pattern><s:rule context="/"><s:assert test="true()">'
        f"{markup}"
        "</s:assert></s:rule></s:pattern>"
    )
    source = _expand(body)
    target = _element(source.root, name)
    replacement = replace(
        target,
        attribute_overrides={"class": "overridden", "added": "yes"},
        removed_attributes=frozenset({"data-x"}),
    )
    compiled = compile_expanded(
        replace(source, root=_replace_wrapper(source.root, target, replacement))
    )

    part = _children_of_type(CompiledMarkup, compiled.patterns[0].rules[0].checks[0].message)[0]
    assert part.attributes == (("class", "overridden"), ("added", "yes"))  # type: ignore[union-attr]


def test_diagnostic_message_value_of_is_compiled() -> None:
    body = (
        _two_patterns()
        + """
      <s:diagnostics>
        <s:diagnostic id="d">detail <s:value-of select="."/></s:diagnostic>
      </s:diagnostics>
    """
    )

    compiled = _compile(body)

    parts = compiled.diagnostics["d"].message
    assert isinstance(_children_of_type(CompiledValueOf, parts)[0].select, HostedExpression)  # type: ignore[union-attr]


def test_property_message_name_is_compiled() -> None:
    body = (
        _two_patterns()
        + """
      <s:properties>
        <s:property id="prop"><s:name path="."/></s:property>
      </s:properties>
    """
    )

    compiled = _compile(body)

    parts = compiled.properties["prop"].message
    assert isinstance(_children_of_type(CompiledName, parts)[0].path, HostedExpression)  # type: ignore[union-attr]


def test_check_metadata_is_retained() -> None:
    body = """
      <s:pattern>
        <s:rule context="/" role="rule-role" flag="rule-flag">
          <s:report id="r" test="true()" role="role" flag="flag"
                    see="urn:see" fpi="public" icon="urn:icon">ok</s:report>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    rule = compiled.patterns[0].rules[0]
    check = rule.checks[0]
    assert rule.role == CompiledMetadata(literal="rule-role")
    assert rule.flag == CompiledMetadata(literal="rule-flag")
    assert check.role == CompiledMetadata(literal="role")
    assert check.flag == CompiledMetadata(literal="flag")
    assert check.severity is None
    assert (check.see, check.fpi, check.icon) == ("urn:see", "public", "urn:icon")
    assert check.kind == "report"


# -- expression budgets -------------------------------------------------------


COUNTED_SCHEMA = """
  <s:let name="g" value="'g'"/>
  <s:phase id="ph">
    <s:let name="p" value="'p'"/>
    <s:active pattern="one"/>
  </s:phase>
  <s:pattern id="one" documents="'doc.xml'">
    <s:let name="pat" value="'pat'"/>
    <s:rule context="/" subject="/">
      <s:let name="r" value="'r'"/>
      <s:assert id="a" test="true()" subject="/" diagnostics="d" properties="prop">
        message <s:value-of select="."/> <s:name path="."/>
      </s:assert>
    </s:rule>
  </s:pattern>
  <s:diagnostics>
    <s:diagnostic id="d">diag <s:value-of select="."/></s:diagnostic>
  </s:diagnostics>
  <s:properties>
    <s:property id="prop"><s:name path="."/></s:property>
  </s:properties>
"""

#: Two pattern documents, two subject paths, five lets, plus one test, one
#: value-of, and two name paths: every compiled query shape is represented.
COUNTED_EXPRESSIONS = 13


def test_max_expressions_counts_every_compiled_expression() -> None:
    compiled = _compile(
        COUNTED_SCHEMA,
        limits=SchematronCompileLimits(max_expressions=COUNTED_EXPRESSIONS),
    )

    pattern = compiled.patterns[0]
    rule = pattern.rules[0]
    check = rule.checks[0]
    assert isinstance(pattern.documents, HostedExpression)
    assert isinstance(rule.context, HostedPattern)
    assert isinstance(rule.subject, HostedExpression)
    assert isinstance(check.test, HostedExpression)
    assert isinstance(check.subject, HostedExpression)
    assert [isinstance(let.value, HostedExpression) for let in compiled.root_lets] == [True]
    assert [isinstance(let.value, HostedExpression) for let in compiled.phases["ph"].lets] == [True]
    assert [isinstance(let.value, HostedExpression) for let in pattern.lets] == [True]
    assert [isinstance(let.value, HostedExpression) for let in rule.lets] == [True]
    assert isinstance(_children_of_type(CompiledValueOf, check.message)[0].select, HostedExpression)  # type: ignore[union-attr]
    assert isinstance(_children_of_type(CompiledName, check.message)[0].path, HostedExpression)  # type: ignore[union-attr]


def test_max_expressions_raises_at_the_first_expression_over_the_bound() -> None:
    with pytest.raises(SchematronLimitError) as info:
        _compile(
            COUNTED_SCHEMA,
            limits=SchematronCompileLimits(max_expressions=COUNTED_EXPRESSIONS - 1),
        )

    assert info.value.stage == "compile"
    assert info.value.budget == "max_expressions"
    assert info.value.configured == COUNTED_EXPRESSIONS - 1
    assert info.value.observed == COUNTED_EXPRESSIONS


def test_zero_expression_budget_fails_on_the_first_expression() -> None:
    with pytest.raises(SchematronLimitError) as info:
        _compile(limits=SchematronCompileLimits(max_expressions=0))

    assert info.value.observed == 1


# -- compiled model -----------------------------------------------------------


def test_compiled_definitions_are_immutable() -> None:
    compiled = _compile(COUNTED_SCHEMA)

    with pytest.raises(FrozenInstanceError):
        compiled.query_binding = "xslt3"  # type: ignore[misc]
    with pytest.raises(TypeError):
        compiled.namespaces["x"] = "urn:x"  # type: ignore[index]
    with pytest.raises(TypeError):
        compiled.phases["other"] = compiled.phases["ph"]  # type: ignore[index]

    check = compiled.patterns[0].rules[0].checks[0]
    assert isinstance(check, CompiledCheck)
    assert isinstance(compiled.patterns[0], CompiledPattern)
    assert isinstance(compiled.root_lets[0], CompiledLet)
    assert isinstance(compiled.patterns[0].rules[0].checks[0].message[0], CompiledText)
    assert tuple(field.name for field in fields(CompiledSchema)) == (
        "query_binding",
        "xslt_version",
        "default_phase",
        "title",
        "schema_version",
        "schematronEdition",
        "phases",
        "patterns",
        "root_lets",
        "namespaces",
        "host",
        "diagnostics",
        "properties",
        "parameters",
        "parameter_type",
    )


def test_compiled_schema_consumes_expanded_effective_attributes() -> None:
    body = """
      <s:pattern abstract="true" id="abs" documents="$docs">
        <s:let name="pat" value="$pv"/>
        <s:rule context="$ctx">
          <s:assert test="$t">ok</s:assert>
        </s:rule>
      </s:pattern>
      <s:pattern is-a="abs" id="instance">
        <s:param name="docs" value="'doc.xml'"/>
        <s:param name="pv" value="'v'"/>
        <s:param name="ctx" value="item"/>
        <s:param name="t" value="@id"/>
      </s:pattern>
    """

    compiled = _compile(body)

    pattern = compiled.patterns[0]
    assert pattern.id == "instance"
    assert isinstance(pattern.documents, HostedExpression)
    assert pattern.documents.source == "'doc.xml'"
    assert isinstance(pattern.lets[0].value, HostedExpression)
    assert pattern.lets[0].value.source == "'v'"
    rule = pattern.rules[0]
    assert isinstance(rule.context, HostedPattern)
    assert rule.context.source == "item"
    assert isinstance(rule.checks[0].test, HostedExpression)
    assert rule.checks[0].test.source == "@id"


def test_pattern_documents_can_use_pattern_lets() -> None:
    body = """
      <s:pattern id="p" documents="$doc">
        <s:let name="doc" value="'document.xml'"/>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    documents = compiled.patterns[0].documents
    assert isinstance(documents, HostedExpression)
    assert documents.source == "$doc"


def test_rule_context_pattern_can_use_schema_lets() -> None:
    body = """
      <s:let name="wanted" value="'a'"/>
      <s:pattern>
        <s:rule context="item[@id = $wanted]">
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    context = compiled.patterns[0].rules[0].context
    assert isinstance(context, HostedPattern)
    assert context.source == "item[@id = $wanted]"


def test_rule_subject_can_use_rule_lets() -> None:
    body = """
      <s:pattern>
        <s:rule context="/" subject="$selected">
          <s:let name="selected" value="."/>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    subject = compiled.patterns[0].rules[0].subject
    assert isinstance(subject, HostedExpression)
    assert subject.source == "$selected"


def test_rule_visit_each_compiles_in_the_rule_scope() -> None:
    body = """
      <s:pattern>
        <s:rule context="/root" visit-each="item[@kind = $only]">
          <s:let name="only" value="'a'"/>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    visit_each = compiled.patterns[0].rules[0].visit_each
    assert isinstance(visit_each, HostedExpression)
    assert visit_each.source == "item[@kind = $only]"


def test_rule_without_visit_each_compiles_none() -> None:
    compiled = _compile()

    assert compiled.patterns[0].rules[0].visit_each is None


def test_invalid_rule_visit_each_is_a_compile_error() -> None:
    body = """
      <s:pattern>
        <s:rule context="/" visit-each="item[">
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="visit-each") as info:
        _compile(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == RULE_NAME


def test_rule_visit_each_rejects_an_undeclared_variable() -> None:
    body = """
      <s:pattern>
        <s:rule context="/" visit-each="$missing">
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="visit-each"):
        _compile(body, attrs='queryBinding="xslt2"')


def test_pattern_and_rule_origins_are_preserved() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """
    source = _expand(body)
    pattern = _element(source.root, PATTERN_NAME)
    rule = _element(source.root, RULE_NAME)
    check = _element(source.root, ASSERT_NAME)

    compiled = _compile(body)

    assert compiled.patterns[0].origin == pattern.origin
    assert compiled.patterns[0].rules[0].origin == rule.origin
    assert compiled.patterns[0].rules[0].checks[0].origin == check.origin


def test_compiled_namespace_map_is_read_only() -> None:
    body = (
        """
      <s:ns prefix="x" uri="urn:x"/>
    """
        + BASIC
    )

    compiled = _compile(body)

    assert dict(compiled.namespaces) == {"x": "urn:x"}


def test_value_of_requires_a_select_attribute() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()"><s:value-of/></s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "select" in str(info.value)


# -- feature gates ------------------------------------------------------------


def test_a_rules_container_supplies_definitions_across_patterns() -> None:
    body = """
      <s:rules>
        <s:rule abstract="true" id="base">
          <s:assert test="@id">ok</s:assert>
        </s:rule>
      </s:rules>
      <s:pattern id="a">
        <s:rule context="item"><s:extends rule="base"/></s:rule>
      </s:pattern>
      <s:pattern id="b">
        <s:rule context="other"><s:extends rule="base"/></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert [pattern.id for pattern in compiled.patterns] == ["a", "b"]
    assert [pattern.rules[0].checks[0].test.source for pattern in compiled.patterns] == [
        "@id",
        "@id",
    ]


@pytest.mark.parametrize(
    "reference",
    [
        '<s:extends href="lib.sch"/>',
        '<s:include href="lib.sch"/>',
    ],
)
def test_a_library_supplies_definitions_through_its_root(tmp_path: Path, reference: str) -> None:
    library_path = tmp_path / "lib.sch"
    library_path.write_text(
        f'<s:library xmlns:s="{NS}"><s:pattern id="shared">'
        '<s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>'
        "</s:pattern></s:library>",
        encoding="utf-8",
    )
    root_path = tmp_path / "root.sch"
    root_path.write_text(
        f'<s:schema xmlns:s="{NS}">{reference}</s:schema>',
        encoding="utf-8",
    )

    compiled = compile_expanded(expand_abstract(_resolved_schema(root_path)))

    assert [pattern.id for pattern in compiled.patterns] == ["shared"]
    assert compiled.patterns[0].origin is not None
    assert compiled.patterns[0].origin.source == str(library_path.resolve())


def test_an_abstract_parameter_default_is_applied_before_queries_compile() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:param name="ctx" value="item"/>
        <s:rule context="$ctx"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs" id="instance"/>
    """

    compiled = _compile(body)

    rule = compiled.patterns[0].rules[0]
    assert rule.context.source == "item"
    assert rule.checks[0].test.source == "@id"


def test_groups_and_patterns_compile_in_native_order_with_kind() -> None:
    body = """
      <s:pattern id="p1">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:group id="g1" role="warning">
        <s:title>Group</s:title>
        <s:p>Paragraph</s:p>
        <s:rule id="g1a" context="item"><s:assert test="false()"/></s:rule>
        <s:rule id="g1b" context="item"><s:assert test="false()"/></s:rule>
      </s:group>
      <s:pattern id="p2">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:group id="empty"/>
    """

    compiled = _compile(body)

    assert [(pattern.id, pattern.kind) for pattern in compiled.patterns] == [
        ("p1", "pattern"),
        ("g1", "group"),
        ("p2", "pattern"),
        ("empty", "group"),
    ]
    group = compiled.patterns[1]
    assert group.origin is not None
    assert [rule.id for rule in group.rules] == ["g1a", "g1b"]
    assert compiled.patterns[3].rules == ()


def test_group_documents_compile_on_the_group() -> None:
    body = """
      <s:group id="g" documents="'sub.xml'">
        <s:rule context="item"><s:assert test="false()"/></s:rule>
      </s:group>
    """

    compiled = _compile(body)

    documents = compiled.patterns[0].documents
    assert compiled.patterns[0].kind == "group"
    assert documents is not None
    assert documents.source == "'sub.xml'"


def test_phase_selects_groups_and_patterns_in_native_order() -> None:
    body = """
      <s:phase id="ph">
        <s:active pattern="g2"/>
        <s:active pattern="p"/>
        <s:active pattern="g1"/>
      </s:phase>
      <s:group id="g1">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:group>
      <s:pattern id="p">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:group id="g2">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:group>
    """

    compiled = _compile(body)

    assert compiled.phases["ph"].patterns == ("g1", "p", "g2")


def test_abstract_group_expands_a_concrete_is_a_group() -> None:
    body = """
      <s:group abstract="true" id="base">
        <s:param name="context" value="item"/>
        <s:param name="doc" value="'sub.xml'"/>
        <s:let name="mark" value="'base'"/>
        <s:rule context="$context">
          <s:assert test="$mark = 'base'"/>
        </s:rule>
      </s:group>
      <s:group is-a="base" id="instance" documents="$doc"/>
    """

    compiled = _compile(body)

    assert [(pattern.id, pattern.kind) for pattern in compiled.patterns] == [("instance", "group")]
    instance = compiled.patterns[0]
    assert [let.name for let in instance.lets] == ["mark"]
    assert instance.documents is not None
    assert instance.documents.source == "'sub.xml'"
    assert instance.rules[0].context.source == "item"
    assert instance.rules[0].checks[0].test.source == "$mark = 'base'"


@pytest.mark.parametrize(
    ("definition", "instance"),
    [
        (
            '<s:pattern abstract="true" id="base"><s:rule context="/">'
            '<s:assert test="true()">ok</s:assert></s:rule></s:pattern>',
            '<s:group is-a="base" id="instance"/>',
        ),
        (
            '<s:group abstract="true" id="base"><s:rule context="/">'
            '<s:assert test="true()">ok</s:assert></s:rule></s:group>',
            '<s:pattern is-a="base" id="instance"/>',
        ),
    ],
)
def test_is_a_must_name_an_abstract_of_the_concrete_kind(definition: str, instance: str) -> None:
    with pytest.raises(SchematronCompileError, match="same kind"):
        _compile(definition + instance)


def test_a_group_and_pattern_share_the_definition_id_namespace() -> None:
    body = """
      <s:pattern id="same">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:group id="same">
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:group>
    """

    with pytest.raises(SchematronCompileError, match="duplicate") as info:
        _compile(body)

    assert "same" in str(info.value)


@pytest.mark.parametrize(
    ("child", "label"),
    [
        ("<s:group/>", "group"),
        ('<s:param name="x" value="1"/>', "param"),
    ],
)
def test_concrete_group_rejects_nested_group_and_param(child: str, label: str) -> None:
    body = f"""
      <s:group id="g">
        {child}
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:group>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert label in str(info.value)


def test_group_include_and_internal_extends_expand_in_place(tmp_path: Path) -> None:
    (tmp_path / "group.sch").write_text(
        f'<s:group xmlns:s="{NS}" id="included">'
        '<s:rule abstract="true" id="base"><s:assert id="shared" test="@id"/></s:rule>'
        '<s:rule id="concrete" context="item"><s:extends rule="base"/></s:rule>'
        "</s:group>",
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(_document('<s:include href="group.sch"/>'), encoding="utf-8")

    compiled = compile_expanded(expand_abstract(_resolved_schema(root)))

    assert [(pattern.id, pattern.kind) for pattern in compiled.patterns] == [("included", "group")]
    assert [rule.id for rule in compiled.patterns[0].rules] == ["concrete"]
    assert compiled.patterns[0].rules[0].checks[0].id == "shared"


def test_a_residual_rules_container_fails_explicitly_without_expansion() -> None:
    body = (
        '<s:rules><s:rule abstract="true" id="base">'
        '<s:assert test="true()">ok</s:assert></s:rule></s:rules>'
    )

    with pytest.raises(SchematronCompileError, match="expanded") as info:
        compile_expanded(_source(body + BASIC))

    assert info.value.location is not None
    assert info.value.location.path[-1].name == RULES_NAME


def test_rule_visit_each_reads_effective_attribute_overlays() -> None:
    source = _source()
    rule = _element(source.root, RULE_NAME)
    overlaid_rule = replace(rule, attribute_overrides={"visit-each": "item"})
    overlaid_root = _replace_wrapper(source.root, rule, overlaid_rule)

    compiled = compile_expanded(expand_abstract(SourceSchema(overlaid_root, source.resources)))

    visit_each = compiled.patterns[0].rules[0].visit_each
    assert isinstance(visit_each, HostedExpression)
    assert visit_each.source == "item"


def test_diagnostics_foreign_children_are_ignored() -> None:
    body = (
        _two_patterns()
        + """
      <s:diagnostics>
        <e:note>foreign</e:note>
        <s:diagnostic id="d">detail</s:diagnostic>
      </s:diagnostics>
    """
    )

    compiled = _compile(body)

    assert tuple(compiled.diagnostics) == ("d",)


def test_top_level_title_and_paragraph_ids_are_validated() -> None:
    body = (
        """
      <s:title>Title</s:title>
      <s:p id="para">Paragraph</s:p>
    """
        + BASIC
    )

    compiled = _compile(body)

    assert len(compiled.patterns) == 1


def test_schema_metadata_is_retained_without_changing_pattern_provenance() -> None:
    body = (
        """
      <s:title>Payment Rules</s:title>
    """
        + BASIC
    )
    attrs = 'schemaVersion="2.1"'
    expanded = _expand(body, attrs=attrs)
    expected = _element(expanded.root, PATTERN_NAME).origin

    compiled = compile_expanded(expanded)

    assert compiled.title == "Payment Rules"
    assert compiled.schema_version == "2.1"
    assert compiled.patterns[0].origin == expected


def test_schema_metadata_absent_and_empty_values_are_distinct() -> None:
    absent = _compile(BASIC)

    assert absent.title is None
    assert absent.schema_version is None

    empty = _compile("<s:title/>" + BASIC, attrs='schemaVersion=""')

    assert empty.title == ""
    assert empty.schema_version == ""


def test_pattern_and_rule_titles_and_paragraphs_are_accepted() -> None:
    body = """
      <s:pattern id="p">
        <s:title>Pattern</s:title>
        <s:p>Paragraph</s:p>
        <s:rule context="/">
          <s:title>Rule</s:title>
          <s:p>Paragraph</s:p>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert len(compiled.patterns[0].rules) == 1


def test_let_content_may_not_contain_schematron_elements() -> None:
    body = (
        """
      <s:let name="v"><s:value-of select="."/></s:let>
    """
        + BASIC
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "let" in str(info.value)


# -- defensive structure after expansion --------------------------------------


def test_top_level_unresolved_extends_fails() -> None:
    source = _source('<s:extends rule="missing"/>' + BASIC)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "extends" in str(info.value)


def test_unknown_top_level_schematron_element_fails() -> None:
    source = _source("<s:unknown/>" + BASIC)

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(source)

    assert "unknown" in str(info.value)


def test_namespace_declaration_requires_a_prefix() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile('<s:ns uri="urn:x"/>')

    assert "prefix" in str(info.value)


def test_let_requires_a_name() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile('<s:let value="1"/>' + BASIC)

    assert "name" in str(info.value)


def test_phase_accepts_foreign_and_documentation_children() -> None:
    body = (
        """
      <s:phase id="ph">
        <e:note>foreign</e:note>
        <s:title>Phase</s:title>
        <s:p id="phase-para">Paragraph</s:p>
        <s:active pattern="p"/>
      </s:phase>
    """
        + BASIC
    )

    compiled = _compile(body)

    assert compiled.phases["ph"].patterns == ("p",)


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("group", '<s:phase id="ph"><s:group/></s:phase>' + BASIC),
        ("rules", '<s:phase id="ph"><s:rules/></s:phase>' + BASIC),
        ("include", '<s:phase id="ph"><s:include href="x.sch"/></s:phase>' + BASIC),
        ("unknown", '<s:phase id="ph"><s:unknown/></s:phase>' + BASIC),
    ],
)
def test_phase_rejects_unsupported_and_unknown_children(label: str, body: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert label in str(info.value)


def test_pattern_accepts_foreign_children() -> None:
    body = """
      <s:pattern id="p">
        <e:note>foreign</e:note>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert len(compiled.patterns) == 1


@pytest.mark.parametrize(
    ("label", "child"),
    [
        ("param", '<s:param name="x" value="1"/>'),
        ("group", "<s:group/>"),
        ("rules", "<s:rules/>"),
        ("include", '<s:include href="x.sch"/>'),
        ("extends", '<s:extends rule="x"/>'),
    ],
)
def test_pattern_rejects_unresolved_and_unsupported_children(label: str, child: str) -> None:
    body = f"""
      <s:pattern id="p">
        {child}
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert label in str(info.value)


def test_rule_accepts_foreign_children() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/" id="r">
          <e:note>foreign</e:note>
          <s:assert test="true()">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body)

    assert compiled.patterns[0].rules[0].id == "r"


def test_rule_rejects_an_unresolved_include() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/"><s:include href="x.sch"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "include" in str(info.value)


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("include", '<s:diagnostics><s:include href="x.sch"/></s:diagnostics>'),
        ("unknown", "<s:diagnostics><s:unknown/></s:diagnostics>"),
    ],
)
def test_diagnostics_reject_unsupported_and_unknown_children(label: str, body: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(_two_patterns() + body)

    assert label in str(info.value)


def test_properties_accept_foreign_children() -> None:
    body = (
        _two_patterns()
        + """
      <s:properties>
        <e:note>foreign</e:note>
        <s:property id="p">value</s:property>
      </s:properties>
    """
    )

    compiled = _compile(body)

    assert tuple(compiled.properties) == ("p",)


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("include", '<s:properties><s:include href="x.sch"/></s:properties>'),
        ("unknown", "<s:properties><s:unknown/></s:properties>"),
    ],
)
def test_properties_reject_unsupported_and_unknown_children(label: str, body: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(_two_patterns() + body)

    assert label in str(info.value)


def test_missing_diagnostic_in_an_existing_section_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()" diagnostics="missing">ok</s:assert>
        </s:rule>
      </s:pattern>
      <s:diagnostics><s:diagnostic id="present">detail</s:diagnostic></s:diagnostics>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "missing" in str(info.value)
    assert "diagnostic" in str(info.value)


def test_missing_property_in_an_existing_section_fails() -> None:
    body = """
      <s:pattern>
        <s:rule context="/">
          <s:assert test="true()" properties="missing">ok</s:assert>
        </s:rule>
      </s:pattern>
      <s:properties><s:property id="present">value</s:property></s:properties>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body)

    assert "missing" in str(info.value)
    assert "property" in str(info.value)


# -- 2025 typed variables, schema parameters, and dynamic metadata -------------


@pytest.mark.parametrize("binding", ["xslt2", "xslt3"])
def test_typed_let_compiles_its_sequence_type_handle(binding: str) -> None:
    body = '<s:let name="n" value="3" as="xs:integer"/>' + BASIC

    compiled = _compile(body, attrs=f'queryBinding="{binding}"')

    let = compiled.root_lets[0]
    assert isinstance(let.as_type, HostedSequenceType)
    assert let.as_type.source == "xs:integer"
    assert let.as_type.location is not None
    assert let.as_type.location.path[-1].name == LET_NAME


def test_untyped_let_keeps_its_original_model() -> None:
    compiled = _compile('<s:let name="v" value="1"/>' + BASIC)

    assert compiled.root_lets[0].as_type is None


def test_invalid_let_sequence_type_is_a_compile_error() -> None:
    body = '<s:let name="v" value="1" as="xs:noSuchType"/>' + BASIC

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert "sequence type" in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1].name == LET_NAME


def test_schema_parameters_compile_defaults_in_lexical_order() -> None:
    body = (
        """
      <s:param name="rate" value="2"/>
      <s:param name="label" value="concat('r', $rate)"/>
    """
        + BASIC
    )

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert tuple(compiled.parameters) == ("rate", "label")
    rate = compiled.parameters["rate"]
    label = compiled.parameters["label"]
    assert isinstance(rate, CompiledParameter)
    assert isinstance(rate.value, HostedExpression)
    assert rate.value.source == "2"
    assert rate.origin is not None
    assert rate.origin.path[-1].name == PARAM_NAME
    assert "${rate}" not in (label.value.source or "")
    assert label.value.source == "concat('r', $rate)"


def test_schema_parameter_requires_a_value() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile('<s:param name="external"/>' + BASIC)

    assert "value" in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1].name == PARAM_NAME


def test_schema_parameter_does_not_accept_an_as_attribute() -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile('<s:param name="external" value="1" as="xs:integer"/>' + BASIC)

    assert "as" in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1].name == PARAM_NAME


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("name", '<s:param value="1"/>'),
        ("NCName", '<s:param name="has space" value="1"/>'),
        ("duplicate", '<s:param name="rate" value="1"/><s:param name="rate" value="2"/>'),
    ],
)
def test_schema_parameter_names_are_required_ncnames_and_unique(label: str, body: str) -> None:
    with pytest.raises(SchematronCompileError) as info:
        _compile(body + BASIC)

    assert label.split()[0] in str(info.value)
    assert info.value.location is not None
    assert info.value.location.path[-1].name == PARAM_NAME


def test_a_parameter_default_cannot_reference_a_later_parameter() -> None:
    body = (
        """
      <s:param name="first" value="$later"/>
      <s:param name="later" value="1"/>
    """
        + BASIC
    )

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert "later" in str(info.value)


def test_schema_parameters_are_visible_to_every_expression_scope() -> None:
    body = """
      <s:param name="rate" value="2"/>
      <s:let name="derived" value="$rate + 1"/>
      <s:pattern id="p">
        <s:let name="twice" value="$derived * 2"/>
        <s:rule context="/">
          <s:let name="local" value="$twice + $rate"/>
          <s:assert test="$local = 8">ok</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert compiled.root_lets[0].value is not None
    assert compiled.root_lets[0].value.source == "$rate + 1"
    assert compiled.patterns[0].lets[0].value is not None
    assert compiled.patterns[0].lets[0].value.source == "$derived * 2"


def test_schema_parameters_from_a_library_closure_are_compiled(tmp_path: Path) -> None:
    library = tmp_path / "library.sch"
    library.write_text(
        f'<s:library xmlns:s="{NS}"><s:param name="rate" value="3"/></s:library>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        f'<s:schema xmlns:s="{NS}" queryBinding="xslt2">'
        '<s:extends href="library.sch"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:assert test="$rate = 3">ok</s:assert>'
        "</s:rule></s:pattern></s:schema>",
        encoding="utf-8",
    )

    compiled = compile_expanded(expand_abstract(_resolved_schema(root)))

    assert tuple(compiled.parameters) == ("rate",)
    assert compiled.parameters["rate"].origin is not None
    assert compiled.parameters["rate"].origin.source == str(library.resolve())


def test_compiled_parameters_are_immutable() -> None:
    compiled = _compile('<s:param name="rate" value="2"/>' + BASIC)

    with pytest.raises(TypeError):
        compiled.parameters["other"] = CompiledParameter(  # type: ignore[index]
            "other", compiled.parameters["rate"].value, None
        )
    assert tuple(compiled.parameters) == ("rate",)


def test_literal_metadata_is_retained_verbatim() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()" role="owner" flag="one two" severity="warning"/>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    check = compiled.patterns[0].rules[0].checks[0]
    assert check.role == CompiledMetadata(literal="owner")
    assert check.flag == CompiledMetadata(literal="one two")
    assert check.severity == CompiledMetadata(literal="warning")


def test_dynamic_metadata_compiles_variable_and_avt_handles() -> None:
    body = """
      <s:let name="roleVar" value="'owner'"/>
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()" role="$roleVar" flag="{$roleVar}" severity="{{literal}}"/>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    check = compiled.patterns[0].rules[0].checks[0]
    assert check.role is not None and check.role.literal is None
    assert isinstance(check.role.template, HostedAttributeValueTemplate)
    assert check.role.template.source == "{$roleVar}"
    assert check.flag is not None and check.flag.literal is None
    assert isinstance(check.flag.template, HostedAttributeValueTemplate)
    assert check.severity is not None and check.severity.literal is None
    assert isinstance(check.severity.template, HostedAttributeValueTemplate)


def test_a_non_exact_variable_text_is_literal_metadata() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()" role="$a + $b"/>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    assert compiled.patterns[0].rules[0].checks[0].role == CompiledMetadata(literal="$a + $b")


def test_invalid_attribute_value_template_metadata_is_a_compile_error() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()" role="unbalanced {"/>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert "role" in str(info.value)
    assert info.value.location is not None


def test_xslt3_message_text_with_braces_compiles_as_a_text_value_template() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()">Value {1 + 1} and {{literal}}</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt3"')

    parts = compiled.patterns[0].rules[0].checks[0].message
    assert any(isinstance(part, CompiledTemplateText) for part in parts)
    templates = [part for part in parts if isinstance(part, CompiledTemplateText)]
    assert isinstance(templates[0].template, HostedTextValueTemplate)
    assert templates[0].template.compiled.expand_text is True


def test_xslt3_message_text_without_braces_stays_literal() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()">plain text</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt3"')

    parts = compiled.patterns[0].rules[0].checks[0].message
    assert parts == (CompiledText("plain text"),)


@pytest.mark.parametrize("binding", ["xslt", "xslt2"])
def test_message_braces_remain_literal_outside_xslt3(binding: str) -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()">{literal} {{brace}}</s:assert>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs=f'queryBinding="{binding}"')

    parts = compiled.patterns[0].rules[0].checks[0].message
    assert not any(isinstance(part, CompiledTemplateText) for part in parts)
    assert CompiledText("{literal} {{brace}}") in parts


def test_malformed_xslt3_message_text_template_is_a_compile_error() -> None:
    body = """
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert test="true()">unbalanced {</s:assert>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt3"')

    assert "text value template" in str(info.value)
    assert info.value.location is not None


def test_abstract_pattern_parameters_remain_compile_time_substitutions() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:param name="ctx" value="item"/>
        <s:rule context="$ctx"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs" id="instance"/>
    """

    compiled = _compile(body)

    assert compiled.parameters == {}
    assert compiled.patterns[0].rules[0].context.source == "item"


def test_schema_parameter_names_are_unique_across_the_library_closure(
    tmp_path: Path,
) -> None:
    library = tmp_path / "library.sch"
    library.write_text(
        f'<s:library xmlns:s="{NS}"><s:param name="rate" value="3"/></s:library>',
        encoding="utf-8",
    )
    root = tmp_path / "root.sch"
    root.write_text(
        f'<s:schema xmlns:s="{NS}" queryBinding="xslt2">'
        '<s:extends href="library.sch"/>'
        '<s:param name="rate" value="4"/>'
        '<s:pattern id="p"><s:rule context="/">'
        '<s:assert test="true()">ok</s:assert>'
        "</s:rule></s:pattern></s:schema>",
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        compile_expanded(expand_abstract(_resolved_schema(root)))

    assert "duplicate" in str(info.value)
    assert "rate" in str(info.value)
    assert info.value.location is not None
    assert info.value.location.source == str(root.resolve())


def test_rule_diagnostic_and_property_metadata_compile_dynamic_forms() -> None:
    body = """
      <s:let name="outer" value="'outer'"/>
      <s:diagnostics>
        <s:diagnostic id="d" role="$outer">diag</s:diagnostic>
      </s:diagnostics>
      <s:properties>
        <s:property id="prop" role="{concat('p-', $outer)}">prop</s:property>
      </s:properties>
      <s:pattern id="p">
        <s:rule id="r" context="/" flag="$outer" role="r-{$outer}">
          <s:assert test="true()"/>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    rule = compiled.patterns[0].rules[0]
    assert rule.flag is not None and isinstance(rule.flag.template, HostedAttributeValueTemplate)
    assert rule.flag.template.source == "{$outer}"
    assert rule.role is not None and isinstance(rule.role.template, HostedAttributeValueTemplate)
    assert compiled.diagnostics["d"].role is not None
    assert isinstance(compiled.diagnostics["d"].role.template, HostedAttributeValueTemplate)
    assert compiled.properties["prop"].role is not None
    assert isinstance(compiled.properties["prop"].role.template, HostedAttributeValueTemplate)


def test_prefixed_exact_metadata_reference_is_compiled_as_a_qname() -> None:
    body = """
      <s:ns prefix="p" uri="urn:vars"/>
      <xsl:variable xmlns:p="urn:vars" name="p:roleValue" select="'owner'"/>
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert id="a" test="true()" role="$p:roleValue"/>
        </s:rule>
      </s:pattern>
    """

    compiled = _compile(body, attrs='queryBinding="xslt2"')

    role = compiled.patterns[0].rules[0].checks[0].role
    assert role is not None
    assert role.template is not None
    assert role.template.source == "{$p:roleValue}"


def test_unresolved_prefixed_metadata_reference_is_static_not_literal() -> None:
    body = """
      <s:ns prefix="p" uri="urn:vars"/>
      <s:pattern id="p">
        <s:rule context="/">
          <s:assert id="a" test="true()" role="$p:missing"/>
        </s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError) as info:
        _compile(body, attrs='queryBinding="xslt2"')

    assert "p:missing" in str(info.value)
    assert info.value.location is not None


@pytest.mark.parametrize(
    ("max_expressions", "raises"),
    [(3, True), (4, False)],
)
def test_parameter_type_counts_toward_the_expression_budget(
    max_expressions: int, raises: bool
) -> None:
    body = '<s:param name="value" value="1"/>' + BASIC
    limits = SchematronCompileLimits(max_expressions=max_expressions)

    if raises:
        with pytest.raises(SchematronLimitError) as info:
            _compile(body, limits=limits)
        assert info.value.budget == "max_expressions"
    else:
        compiled = _compile(body, limits=limits)
        assert compiled.parameter_type is not None


# -- 2025 active-pattern/group SVRL metadata --------------------------------


def test_pattern_and_group_title_role_and_documents_source_compile() -> None:
    body = """
      <s:pattern id="p" role="main-role">
        <s:title>Pattern Title</s:title>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:pattern>
      <s:group id="g" role="group-role" documents="'sub.xml'">
        <s:title/>
        <s:rule context="/"><s:assert test="true()">ok</s:assert></s:rule>
      </s:group>
      <s:group id="plain"/>
    """

    compiled = _compile(body)

    pattern, group, plain = compiled.patterns
    assert (pattern.title, pattern.role, pattern.documents_source) == (
        "Pattern Title",
        CompiledMetadata(literal="main-role"),
        None,
    )
    assert (group.title, group.role, group.documents_source) == (
        "",
        CompiledMetadata(literal="group-role"),
        "'sub.xml'",
    )
    assert (plain.title, plain.role, plain.documents_source) == (None, None, None)


def test_is_a_instance_metadata_comes_from_the_abstract_definition() -> None:
    body = """
      <s:pattern abstract="true" id="abs" role="definition-role">
        <s:title>Definition Title</s:title>
        <s:param name="ctx" value="item"/>
        <s:rule context="$ctx"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs" id="instance" role="instance-role">
        <s:title>Instance Title</s:title>
        <s:param name="ctx" value="item"/>
      </s:pattern>
    """

    compiled = _compile(body)
    [pattern] = compiled.patterns

    # Only the instance id and documents override the definition; authored
    # instance title and role are metadata the definition owns.
    assert pattern.id == "instance"
    assert pattern.title == "Definition Title"
    assert pattern.role == CompiledMetadata(literal="definition-role")
