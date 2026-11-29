"""Abstract rule and pattern expansion over the resolved source model.

Expansion rewrites immutable source wrappers only: internal ``extends`` splices
abstract-rule children, ``is-a`` patterns instantiate abstract patterns with
parameter substitution, and every abstract definition is removed from active
content.  The XDM tree and admitted resource tuple are never replaced or
mutated.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

import pyxsd.schematron.expand as expand_module
from pyxsd.locations import PathStep
from pyxsd.namespaces import clark
from pyxsd.schematron.errors import SchematronCompileError, SchematronLimitError
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.ir import (
    ASSERT_NAME,
    EXTENDS_NAME,
    LET_NAME,
    NAME_NAME,
    PARAM_NAME,
    PATTERN_NAME,
    REPORT_NAME,
    RULE_NAME,
    SCHEMATRON_NS,
    VALUE_OF_NAME,
    SourceElement,
    SourceSchema,
)
from pyxsd.schematron.limits import SchematronCompileLimits
from pyxsd.schematron.resources import load_schema_source
from pyxsd.xdm.nodes import NodeKind

NS = SCHEMATRON_NS

NORMAL_PATTERN = """
  <s:pattern id="p">
    <s:rule context="item">
      <s:assert test="@id">ok</s:assert>
    </s:rule>
  </s:pattern>
"""

EXTENDS_SCHEMA = """
  <s:pattern id="p">
    <s:rule abstract="true" id="base">
      <s:let name="v" value="'x'"/>
      <s:assert test="@id">abstract</s:assert>
    </s:rule>
    <s:rule context="item">
      <s:assert test="@name">own</s:assert>
      <s:extends rule="base"/>
      <s:report test="@flag">late</s:report>
    </s:rule>
  </s:pattern>
"""

CHAINED_EXTENDS_SCHEMA = """
  <s:pattern>
    <s:rule abstract="true" id="a">
      <s:extends rule="b"/>
    </s:rule>
    <s:rule abstract="true" id="b">
      <s:extends rule="c"/>
    </s:rule>
    <s:rule abstract="true" id="c">
      <s:assert test="@leaf">leaf</s:assert>
    </s:rule>
    <s:rule context="item">
      <s:extends rule="a"/>
    </s:rule>
  </s:pattern>
"""

ABSTRACT_PATTERN_SCHEMA = """
  <s:pattern abstract="true" id="abs" documents="$docs" see="urn:example:doc">
    <s:let name="pat" value="$pv"/>
    <s:rule context="$ctx">
      <s:let name="local" value="$rv"/>
      <s:assert test="$t">keep $ctx</s:assert>
      <s:assert test="$t"><s:name path="$np"/><s:value-of select="$vs"/></s:assert>
      <s:report test="$rt">report</s:report>
    </s:rule>
  </s:pattern>
  <s:pattern is-a="abs" id="instance">
    <s:param name="docs" value="'def.xml'"/>
    <s:param name="pv" value="'pattern'"/>
    <s:param name="ctx" value="item"/>
    <s:param name="rv" value="'rule'"/>
    <s:param name="t" value="@id"/>
    <s:param name="np" value="@code"/>
    <s:param name="vs" value="string(.)"/>
    <s:param name="rt" value="@flag"/>
  </s:pattern>
"""


def _nested_diamond(depth: int) -> str:
    """Return a pattern whose depth-N abstract rule splices 2**N asserts."""
    rules = ['    <s:rule abstract="true" id="d0"><s:assert test="@leaf">leaf</s:assert></s:rule>']
    for level in range(1, depth + 1):
        previous = f"d{level - 1}"
        rules.append(
            f'    <s:rule abstract="true" id="d{level}">'
            f'<s:extends rule="{previous}"/>'
            f'<s:extends rule="{previous}"/>'
            "</s:rule>"
        )
    rules.append(f'    <s:rule context="item"><s:extends rule="d{depth}"/></s:rule>')
    return f"<s:pattern>{''.join(rules)}</s:pattern>"


def _schema(body: str) -> SourceSchema:
    document = f'<s:schema xmlns:s="{NS}" xmlns:e="urn:example">{body}</s:schema>'
    return load_schema_source(io.StringIO(document))


def _expand(body: str, *, limits: SchematronCompileLimits | None = None) -> SourceSchema:
    return expand_abstract(_schema(body), limits=limits)


def _children(wrapper: SourceElement, name: str) -> tuple[SourceElement, ...]:
    return tuple(child for child in wrapper.children if child.element.name == name)


def _one(wrapper: SourceElement, name: str) -> SourceElement:
    matches = _children(wrapper, name)
    assert len(matches) == 1
    return matches[0]


def _walk(wrapper: SourceElement):
    yield wrapper
    for child in wrapper.children:
        yield from _walk(child)


def _element_count(wrapper: SourceElement) -> int:
    return sum(1 for _ in _walk(wrapper))


def _text(wrapper: SourceElement) -> str:
    return "".join(
        child.string_value for child in wrapper.element.children if child.kind is NodeKind.TEXT
    )


def _has_active_abstract(root: SourceElement) -> bool:
    return any(wrapper.attribute("abstract") == "true" for wrapper in _walk(root))


def test_internal_extends_copies_children_and_preserves_both_origins() -> None:
    schema = _schema(EXTENDS_SCHEMA)
    original_pattern = _one(schema.root, PATTERN_NAME)
    original_abstract, original_concrete = original_pattern.children
    original_let, original_assert = original_abstract.children
    original_own_assert = original_concrete.children[0]

    result = expand_abstract(schema)
    pattern = _one(result.root, PATTERN_NAME)

    assert _has_active_abstract(result.root) is False
    assert [child.element.name for child in pattern.children] == [RULE_NAME]
    concrete = pattern.children[0]
    assert concrete.attribute("context") == "item"
    assert [child.element.name for child in concrete.children] == [
        ASSERT_NAME,
        LET_NAME,
        ASSERT_NAME,
        REPORT_NAME,
    ]
    assert concrete.origin == original_concrete.origin
    assert concrete.children[0].origin == original_own_assert.origin
    copied_let, copied_assert = concrete.children[1], concrete.children[2]
    assert copied_let.origin == original_let.origin
    assert copied_assert.origin == original_assert.origin
    assert copied_assert.element is original_assert.element
    assert copied_assert.attribute("test") == "@id"
    assert all(wrapper.element.name != EXTENDS_NAME for wrapper in _walk(result.root))


def test_chained_abstract_rules_expand_once_and_are_removed() -> None:
    result = _expand(CHAINED_EXTENDS_SCHEMA)
    pattern = _one(result.root, PATTERN_NAME)

    assert [child.element.name for child in pattern.children] == [RULE_NAME]
    concrete = pattern.children[0]
    assert [child.element.name for child in concrete.children] == [ASSERT_NAME]
    assert concrete.children[0].attribute("test") == "@leaf"
    assert len(_children(pattern, RULE_NAME)) == 1, (
        "abstract rule definitions must leave no active rules"
    )


def test_finite_extend_diamonds_are_not_cycles() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="a">
          <s:extends rule="b"/>
          <s:extends rule="c"/>
        </s:rule>
        <s:rule abstract="true" id="b"><s:extends rule="d"/></s:rule>
        <s:rule abstract="true" id="c"><s:extends rule="d"/></s:rule>
        <s:rule abstract="true" id="d"><s:assert test="@leaf">leaf</s:assert></s:rule>
        <s:rule context="item"><s:extends rule="a"/></s:rule>
      </s:pattern>
    """

    result = _expand(body, limits=SchematronCompileLimits(max_expanded_elements=2))
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)

    assert [child.element.name for child in rule.children] == [ASSERT_NAME, ASSERT_NAME]
    assert all(child.attribute("test") == "@leaf" for child in rule.children)


def test_chained_extends_charge_the_final_spliced_tree_once() -> None:
    schema = _schema(CHAINED_EXTENDS_SCHEMA)

    result = expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=1))
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    assert [child.element.name for child in rule.children] == [ASSERT_NAME]

    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=0))

    assert info.value.observed == 1


def test_abstract_pattern_expands_rules_and_internal_extends() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule abstract="true" id="base">
          <s:assert test="@id">base</s:assert>
        </s:rule>
        <s:rule context="$ctx">
          <s:extends rule="base"/>
          <s:report test="@flag">inline</s:report>
        </s:rule>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="ctx" value="item"/>
      </s:pattern>
    """

    schema = _schema(body)
    definition, instance = schema.root.children
    result = expand_abstract(schema)
    pattern = _one(result.root, PATTERN_NAME)

    assert pattern.attribute("abstract") is None
    assert pattern.attribute("id") is None
    assert pattern.attribute("is-a") is None
    assert pattern.origin == instance.origin
    assert [child.element.name for child in pattern.children] == [RULE_NAME]
    rule = pattern.children[0]
    assert rule.origin == definition.children[1].origin
    assert rule.attribute("context") == "item"
    assert [child.element.name for child in rule.children] == [ASSERT_NAME, REPORT_NAME]
    assert rule.children[0].attribute("test") == "@id"


def test_parameter_substitution_covers_every_query_attribute() -> None:
    result = _expand(ABSTRACT_PATTERN_SCHEMA)

    assert _has_active_abstract(result.root) is False
    pattern = _one(result.root, PATTERN_NAME)
    assert pattern.attribute("abstract") is None
    assert pattern.attribute("is-a") is None
    assert pattern.attribute("id") == "instance"
    assert pattern.attribute("documents") == "'def.xml'"
    assert pattern.attribute("see") == "urn:example:doc"
    assert pattern.namespaces["e"] == "urn:example"
    assert [child.element.name for child in pattern.children] == [LET_NAME, RULE_NAME]
    assert pattern.children[0].attribute("value") == "'pattern'"

    rule = pattern.children[1]
    assert rule.attribute("context") == "item"
    assert [child.element.name for child in rule.children] == [
        LET_NAME,
        ASSERT_NAME,
        ASSERT_NAME,
        REPORT_NAME,
    ]
    assert rule.children[0].attribute("value") == "'rule'"

    first, second = rule.children[1], rule.children[2]
    assert first.attribute("test") == "@id"
    assert _text(first) == "keep $ctx", "text content is not a query attribute"
    assert second.attribute("test") == "@id"
    name = _one(second, NAME_NAME)
    value_of = _one(second, VALUE_OF_NAME)
    assert name.attribute("path") == "@code"
    assert value_of.attribute("select") == "string(.)"
    assert rule.children[3].attribute("test") == "@flag"
    assert _children(pattern, PARAM_NAME) == ()


@pytest.mark.parametrize(
    ("element", "target_name"),
    [
        (
            '<s:rule context="item" subject="$only"><s:assert test="@id">ok</s:assert></s:rule>',
            RULE_NAME,
        ),
        (
            '<s:rule context="item"><s:assert test="@id" subject="$only">ok</s:assert></s:rule>',
            ASSERT_NAME,
        ),
        (
            '<s:rule context="item"><s:report test="@id" subject="$only">ok</s:report></s:rule>',
            REPORT_NAME,
        ),
    ],
)
def test_a_parameter_used_only_in_subject_is_discovered_and_substituted(
    element: str, target_name: str
) -> None:
    body = f"""
      <s:pattern abstract="true" id="abs">{element}</s:pattern>
      <s:pattern is-a="abs">
        <s:param name="only" value="node()"/>
      </s:pattern>
    """

    result = _expand(body)
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    target = rule if target_name == RULE_NAME else _one(rule, target_name)

    assert target.attribute("subject") == "node()"


def test_subject_parameters_substitute_on_rule_assert_and_report() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$ctx" subject="$rule-subject">
          <s:assert test="$test" subject="$assert-subject">ok</s:assert>
          <s:report test="$test" subject="$report-subject">report</s:report>
        </s:rule>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="ctx" value="item"/>
        <s:param name="test" value="@id"/>
        <s:param name="rule-subject" value="ancestor::*"/>
        <s:param name="assert-subject" value="self::*"/>
        <s:param name="report-subject" value="child::*"/>
      </s:pattern>
    """

    rule = _one(_one(_expand(body).root, PATTERN_NAME), RULE_NAME)

    assert rule.attribute("subject") == "ancestor::*"
    assert _one(rule, ASSERT_NAME).attribute("subject") == "self::*"
    assert _one(rule, REPORT_NAME).attribute("subject") == "child::*"


def test_parameter_names_follow_ncname_grammar_and_prefixes() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$p = $p2 and $p-name and $a $ab"/>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="p" value="A"/>
        <s:param name="p2" value="B"/>
        <s:param name="p-name" value="C"/>
        <s:param name="a" value="short"/>
        <s:param name="ab" value="long"/>
      </s:pattern>
    """

    result = _expand(body)

    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    assert rule.attribute("context") == "A = B and C and short long"


def test_unsupplied_prefixes_and_qualified_references_are_untouched() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$p $p2 $p:local"/>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="p" value="A"/>
      </s:pattern>
    """

    result = _expand(body)

    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    assert rule.attribute("context") == "A $p2 $p:local"


def test_instances_without_ids_do_not_inherit_the_definition_id() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs"/>
      <s:pattern is-a="abs"/>
    """

    result = _expand(body)
    instances = _children(result.root, PATTERN_NAME)

    assert len(instances) == 2
    assert [instance.attribute("id") for instance in instances] == [None, None]
    assert all(instance.attribute("abstract") is None for instance in instances)


def test_parameter_values_are_not_substituted_again() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$a"/>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="a" value="$b"/>
      </s:pattern>
    """

    result = _expand(body)

    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    assert rule.attribute("context") == "$b"


def test_instance_documents_win_then_definition_documents_apply() -> None:
    definition = """
      <s:pattern abstract="true" id="abs" documents="$docs">
        <s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
    """

    own = _expand(
        definition
        + """
          <s:pattern is-a="abs" documents="'own.xml'">
            <s:param name="docs" value="'def.xml'"/>
          </s:pattern>
        """
    )
    inherited = _expand(
        definition
        + """
          <s:pattern is-a="abs">
            <s:param name="docs" value="'def.xml'"/>
          </s:pattern>
        """
    )

    assert _one(own.root, PATTERN_NAME).attribute("documents") == "'own.xml'"
    assert _one(inherited.root, PATTERN_NAME).attribute("documents") == "'def.xml'"


def test_expansion_does_not_mutate_the_source_or_replace_resources() -> None:
    schema = _schema(ABSTRACT_PATTERN_SCHEMA)
    original_pattern = schema.root.children[0]
    original_rule = _one(original_pattern, RULE_NAME)

    result = expand_abstract(schema)

    assert result.resources == schema.resources
    assert result.root is not schema.root
    assert len(_children(schema.root, PATTERN_NAME)) == 2
    assert len(_children(schema.root, PARAM_NAME)) == 0
    assert original_rule.element.attribute("context") is not None
    assert original_rule.element.attribute("context").string_value == "$ctx"
    assert original_rule.attribute("context") == "$ctx"


def test_non_pattern_schema_children_and_pattern_lets_are_preserved() -> None:
    body = """
      <s:let name="global" value="'g'"/>
      <s:pattern id="p">
        <s:let name="local" value="'l'"/>
        <s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
    """

    result = _expand(body)

    assert [child.element.name for child in result.root.children] == [
        LET_NAME,
        PATTERN_NAME,
    ]
    pattern = _one(result.root, PATTERN_NAME)
    assert [child.element.name for child in pattern.children] == [LET_NAME, RULE_NAME]
    assert pattern.children[0].attribute("value") == "'l'"


def test_instance_content_other_than_params_is_not_copied() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$ctx"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:title>Instance</s:title>
        <s:param name="ctx" value="item"/>
      </s:pattern>
    """

    result = _expand(body)
    pattern = _one(result.root, PATTERN_NAME)

    assert [child.element.name for child in pattern.children] == [RULE_NAME]
    assert not any(child.element.name == clark(NS, "title") for child in pattern.children)


def test_normal_pattern_without_abstract_work_passes_a_zero_budget() -> None:
    schema = _schema(NORMAL_PATTERN)
    original_rule = _one(_one(schema.root, PATTERN_NAME), RULE_NAME)
    original_assert = _one(original_rule, ASSERT_NAME)

    result = expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=0))
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)

    assert rule.attribute("context") == "item"
    assert rule.children[0].element is original_assert.element


def test_missing_is_a_reference_is_a_compile_error(tmp_path: Path) -> None:
    path = tmp_path / "schema.sch"
    path.write_text(
        f'<s:schema xmlns:s="{NS}"><s:pattern is-a="missing"/></s:schema>',
        encoding="utf-8",
    )

    with pytest.raises(SchematronCompileError) as info:
        expand_abstract(load_schema_source(path))

    assert info.value.location is not None
    assert info.value.location.source == str(path.resolve())
    assert info.value.location.path == (
        PathStep(clark(NS, "schema"), 1),
        PathStep(PATTERN_NAME, 1),
    )


def test_is_a_to_a_non_abstract_pattern_is_a_compile_error() -> None:
    body = """
      <s:pattern id="concrete"/>
      <s:pattern is-a="concrete"/>
    """

    with pytest.raises(SchematronCompileError, match="not abstract"):
        _expand(body)


def test_missing_extends_reference_is_a_compile_error() -> None:
    body = """
      <s:pattern>
        <s:rule context="item"><s:extends rule="missing"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="abstract rule") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == EXTENDS_NAME


def test_extends_to_a_concrete_rule_is_a_compile_error() -> None:
    body = """
      <s:pattern>
        <s:rule context="item" id="base"><s:assert test="@id">ok</s:assert></s:rule>
        <s:rule context="other"><s:extends rule="base"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="not abstract"):
        _expand(body)


def test_extends_cannot_reach_a_rule_in_another_pattern() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="base"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern>
        <s:rule context="item"><s:extends rule="base"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="abstract rule"):
        _expand(body)


def test_extends_without_a_rule_reference_is_a_compile_error() -> None:
    body = """
      <s:pattern>
        <s:rule context="item"><s:extends/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="rule reference"):
        _expand(body)


def test_unused_abstract_rule_extends_is_still_validated() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="base"><s:extends rule="missing"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="abstract rule") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == EXTENDS_NAME


def test_unused_abstract_rule_cycle_is_still_validated() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="a"><s:extends rule="b"/></s:rule>
        <s:rule abstract="true" id="b"><s:extends rule="a"/></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="cycle") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == EXTENDS_NAME


def test_unknown_parameter_is_a_compile_error(tmp_path: Path) -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$used"/>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="used" value="item"/>
        <s:param name="extra" value="x"/>
      </s:pattern>
    """
    document = f'<s:schema xmlns:s="{NS}">{body}</s:schema>'
    path = tmp_path / "schema.sch"
    path.write_text(document, encoding="utf-8")

    with pytest.raises(SchematronCompileError, match="unknown parameter") as info:
        expand_abstract(load_schema_source(path))

    assert info.value.location is not None
    assert info.value.location.source == str(path.resolve())
    assert info.value.location.path[-1] == PathStep(PARAM_NAME, 2)


@pytest.mark.parametrize(
    ("param", "message"),
    [
        ('<s:param value="x"/>', "parameter name"),
        ('<s:param name="" value="x"/>', "parameter name"),
        ('<s:param name="1bad" value="x"/>', "parameter name"),
        ('<s:param name="p:q" value="x"/>', "parameter name"),
        ('<s:param name="p"/>', "non-empty value"),
        ('<s:param name="p" value=""/>', "non-empty value"),
        ('<s:param name="p" value="  "/>', "non-empty value"),
    ],
)
def test_a_parameter_requires_a_valid_name_and_non_empty_value(param: str, message: str) -> None:
    body = f"""
      <s:pattern abstract="true" id="abs">
        <s:rule context="$p"/>
      </s:pattern>
      <s:pattern is-a="abs">{param}</s:pattern>
    """

    with pytest.raises(SchematronCompileError, match=message) as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == PARAM_NAME


def test_duplicate_parameter_names_are_a_compile_error() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="$p"/>
      </s:pattern>
      <s:pattern is-a="abs">
        <s:param name="p" value="one"/>
        <s:param name="p" value="two"/>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="duplicate parameter") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PARAM_NAME, 2)


def test_duplicate_pattern_identifiers_are_a_compile_error() -> None:
    body = """
      <s:pattern id="dup"/>
      <s:pattern id="dup"/>
    """

    with pytest.raises(SchematronCompileError, match="duplicate pattern") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PATTERN_NAME, 2)


def test_duplicate_rule_identifiers_in_a_pattern_are_a_compile_error() -> None:
    body = """
      <s:pattern>
        <s:rule context="item" id="dup"/>
        <s:rule context="other" id="dup"/>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match="duplicate rule") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(RULE_NAME, 2)


def test_an_abstract_pattern_requires_a_non_empty_id() -> None:
    body = """
      <s:pattern abstract="true">
        <s:rule context="item"/>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match=r"abstract pattern.*id") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PATTERN_NAME, 1)


def test_an_abstract_rule_requires_a_non_empty_id() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
    """

    with pytest.raises(SchematronCompileError, match=r"abstract rule.*id") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(RULE_NAME, 1)


def test_a_pattern_cannot_be_abstract_and_instantiate_another() -> None:
    body = '<s:pattern abstract="true" is-a="other" id="both"/>'

    with pytest.raises(SchematronCompileError, match=r"abstract.*is-a") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1] == PathStep(PATTERN_NAME, 1)


def test_an_empty_is_a_reference_is_a_compile_error() -> None:
    with pytest.raises(SchematronCompileError, match="non-empty is-a"):
        _expand('<s:pattern is-a=""/>')


@pytest.mark.parametrize(
    "definitions",
    [
        """
          <s:rule abstract="true" id="a"><s:extends rule="a"/></s:rule>
          <s:rule context="item"><s:extends rule="a"/></s:rule>
        """,
        """
          <s:rule abstract="true" id="a"><s:extends rule="b"/></s:rule>
          <s:rule abstract="true" id="b"><s:extends rule="a"/></s:rule>
          <s:rule context="item"><s:extends rule="a"/></s:rule>
        """,
    ],
)
def test_true_abstract_rule_cycles_are_compile_errors(definitions: str) -> None:
    body = f"<s:pattern>{definitions}</s:pattern>"

    with pytest.raises(SchematronCompileError, match="cycle") as info:
        _expand(body)

    assert info.value.location is not None
    assert info.value.location.path[-1].name == EXTENDS_NAME


def test_max_expanded_elements_bounds_abstract_pattern_instantiation() -> None:
    body = """
      <s:pattern abstract="true" id="abs">
        <s:rule context="item"><s:assert test="@id">ok</s:assert></s:rule>
      </s:pattern>
      <s:pattern is-a="abs" id="instance"/>
    """
    schema = _schema(body)

    result = expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=3))
    assert _element_count(_one(result.root, PATTERN_NAME)) == 3

    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=2))

    assert info.value.stage == "compile"
    assert info.value.budget == "max_expanded_elements"
    assert info.value.configured == 2
    assert info.value.observed == 3
    assert not isinstance(info.value, SchematronCompileError)


def test_max_expanded_elements_bounds_internal_extends_splicing() -> None:
    body = """
      <s:pattern>
        <s:rule abstract="true" id="base">
          <s:assert test="@id"><s:name path="@code"/></s:assert>
        </s:rule>
        <s:rule context="item"><s:extends rule="base"/></s:rule>
      </s:pattern>
    """
    schema = _schema(body)

    result = expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=2))
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)
    assert [child.element.name for child in rule.children] == [ASSERT_NAME]
    assert _one(rule.children[0], NAME_NAME).element is not None

    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=1))

    assert info.value.budget == "max_expanded_elements"
    assert info.value.observed == 2


def test_nested_diamond_counts_exactly_at_the_budget_bound() -> None:
    schema = _schema(_nested_diamond(5))

    result = expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=32))
    rule = _one(_one(result.root, PATTERN_NAME), RULE_NAME)

    assert len(rule.children) == 32
    assert all(child.attribute("test") == "@leaf" for child in rule.children)

    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=31))

    assert info.value.configured == 31
    assert info.value.observed == 32


def test_nested_diamond_budget_stops_materialization_early(monkeypatch) -> None:
    schema = _schema(_nested_diamond(16))
    real_replace = expand_module.replace
    replacements = 0

    def counting_replace(value, **changes):
        nonlocal replacements
        replacements += 1
        return real_replace(value, **changes)

    monkeypatch.setattr(expand_module, "replace", counting_replace)

    with pytest.raises(SchematronLimitError) as info:
        expand_abstract(schema, limits=SchematronCompileLimits(max_expanded_elements=16))

    assert info.value.configured == 16
    assert info.value.observed == 17
    # The full depth-16 diamond would splice 2**16 asserts.  Charging before
    # each produced wrapper keeps construction near the configured bound.
    assert replacements < 100, "the failing branch must not be fully materialized"
