"""Public Schematron budgets: independent bounds and typed failures.

Compilation budgets are reported with their stage and field, and so are
validation budgets.  ``max_outcomes`` bounds retained findings, while the
shared execution ledger bounds driver work with ``max_steps`` and admitted
subordinate documents with ``max_documents``.  Exhausting one never masks or
depends on another, and no limit failure returns a partial report.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pyxsd.schematron import (
    SchematronCompileLimits,
    SchematronLimitError,
    SchematronSchema,
    SchematronValidationLimits,
)
from pyxsd.schematron import (
    compile as compile_schematron,
)
from pyxsd.schematron.compiler import compile_expanded
from pyxsd.schematron.expand import expand_abstract
from pyxsd.schematron.limits import SchematronBudgetCounter
from pyxsd.schematron.resources import load_schema_source, resolve_resources
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xslt.runtime.frames import ExecutionLimits

NS = "http://purl.oclc.org/dsdl/schematron"

TWO_ASSERTS = (
    f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root">
      <assert id="a1" test="false()"/>
      <assert id="a2" test="false()"/>
    </rule>
  </pattern>
</schema>"""
).encode()

INCLUDING_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <include href="rules.sch"/>
</schema>"""
).encode()

INCLUDED_PATTERN = (
    f"""<pattern xmlns="{NS}" id="p">
  <rule context="/root"><assert id="a" test="false()"/></rule>
</pattern>"""
).encode()

DOCUMENTS_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p" documents="('sub1.xml', 'sub2.xml')">
    <rule context="//item"><assert id="a" test="false()">item</assert></rule>
  </pattern>
</schema>"""
).encode()


@pytest.mark.parametrize(
    ("limits", "budget", "observed"),
    [
        (SchematronCompileLimits(max_resources=0), "max_resources", 1),
        (SchematronCompileLimits(max_expressions=0), "max_expressions", 1),
    ],
)
def test_compile_limit_errors_expose_stage_and_field(
    limits: SchematronCompileLimits, budget: str, observed: int
) -> None:
    with pytest.raises(SchematronLimitError) as caught:
        compile_schematron(TWO_ASSERTS, limits=limits)

    assert (caught.value.stage, caught.value.budget) == ("compile", budget)
    assert (caught.value.configured, caught.value.observed) == (0, observed)


def test_expansion_budget_is_reported_before_materializing(tmp_path: Path) -> None:
    (tmp_path / "rules.sch").write_bytes(INCLUDED_PATTERN)
    schema_path = tmp_path / "schema.sch"
    schema_path.write_bytes(INCLUDING_SCHEMA)

    with pytest.raises(SchematronLimitError) as caught:
        compile_schematron(schema_path, limits=SchematronCompileLimits(max_expanded_elements=0))

    assert (caught.value.stage, caught.value.budget) == ("compile", "max_expanded_elements")
    assert (caught.value.configured, caught.value.observed) == (0, 1)


#: Three spliced elements, then three more produced by abstract expansion.
COMBINED_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <pattern abstract="true" id="abs">
    <rule context="$ctx"><assert id="a" test="false()">a</assert></rule>
  </pattern>
  <pattern is-a="abs"><param name="ctx" value="/root/a"/></pattern>
  <include href="inc.sch"/>
</schema>"""
).encode()
COMBINED_ELEMENTS = 6


_INCLUDED_RULE = (
    f"""<pattern xmlns="{NS}" id="p">
  <rule context="/root"><assert id="i" test="false()">i</assert></rule>
</pattern>"""
).encode()


def _combined_budget_schema(tmp_path: Path) -> Path:
    (tmp_path / "rules.sch").write_bytes(_INCLUDED_RULE)
    schema_path = tmp_path / "schema.sch"
    schema_path.write_bytes(COMBINED_SCHEMA.replace(b"inc.sch", b"rules.sch"))
    return schema_path


@pytest.mark.parametrize(
    ("limit", "observed"),
    [(COMBINED_ELEMENTS, None), (COMBINED_ELEMENTS - 1, COMBINED_ELEMENTS), (3, 4), (0, 1)],
)
def test_one_budget_bounds_closure_and_expansion_together(
    tmp_path: Path, limit: int, observed: int | None
) -> None:
    """No stage exceeds the bound alone; only their combined count can."""
    schema_path = _combined_budget_schema(tmp_path)
    limits = SchematronCompileLimits(max_expanded_elements=limit)

    def compile_with_budget() -> SchematronSchema:
        return compile_schematron(schema_path, limits=limits)

    if observed is None:
        schema = compile_with_budget()
        # Candidate order fires the included root rule before the expanded one.
        assert [outcome.check_id for outcome in schema.validate(b"<root><a/></root>").outcomes] == [
            "i",
            "a",
        ]
        return
    with pytest.raises(SchematronLimitError) as caught:
        compile_with_budget()
    assert (caught.value.stage, caught.value.budget, caught.value.configured) == (
        "compile",
        "max_expanded_elements",
        limit,
    )
    assert caught.value.observed == observed


def test_each_stage_alone_fits_a_bound_the_pipeline_exhausts(tmp_path: Path) -> None:
    """The helper contract: each stage keeps its own budget when called alone."""
    schema_path = _combined_budget_schema(tmp_path)
    limits = SchematronCompileLimits(max_expanded_elements=5)

    resolved = resolve_resources(load_schema_source(schema_path), limits=limits)
    expanded = expand_abstract(resolved, limits=limits)
    assert compile_expanded(expanded, limits=limits)

    shared = SchematronBudgetCounter("compile", limits)
    resolved = resolve_resources(load_schema_source(schema_path), counter=shared)
    with pytest.raises(SchematronLimitError) as caught:
        expand_abstract(resolved, counter=shared)
    assert caught.value.observed == COMBINED_ELEMENTS


def test_a_shared_counter_carries_its_count_into_expression_compilation(tmp_path) -> None:
    schema_path = _combined_budget_schema(tmp_path)
    # Compilation charges the two rule contexts and two tests to the counter
    # the earlier stages already used, so its own budget applies unchanged.
    shared = SchematronBudgetCounter("compile", SchematronCompileLimits(max_expressions=3))
    resolved = resolve_resources(load_schema_source(schema_path), counter=shared)
    expanded = expand_abstract(resolved, counter=shared)

    with pytest.raises(SchematronLimitError) as caught:
        compile_expanded(expanded, counter=shared)

    assert (caught.value.budget, caught.value.configured, caught.value.observed) == (
        "max_expressions",
        3,
        4,
    )


@pytest.mark.parametrize("stage", ["resolve", "expand", "compile"])
def test_a_stage_rejects_limits_combined_with_a_counter(tmp_path: Path, stage: str) -> None:
    schema_path = _combined_budget_schema(tmp_path)
    resolved = resolve_resources(load_schema_source(schema_path))
    expanded = expand_abstract(resolved)
    counter = SchematronBudgetCounter("compile", SchematronCompileLimits())
    limits = SchematronCompileLimits(max_expanded_elements=1)
    loads = (load_schema_source(schema_path), resolved, expanded)
    stages = (resolve_resources, expand_abstract, compile_expanded)
    index = ("resolve", "expand", "compile").index(stage)

    with pytest.raises(ValueError, match="not both"):
        stages[index](loads[index], limits=limits, counter=counter)


def test_max_outcomes_reports_its_own_field() -> None:
    schema = compile_schematron(TWO_ASSERTS)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            b"<root/>",
            limits=SchematronValidationLimits(
                max_outcomes=0, execution=ExecutionLimits(max_steps=1_000)
            ),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_outcomes")
    assert (caught.value.configured, caught.value.observed) == (0, 1)


def test_tiny_max_steps_exhausts_on_driver_work_not_expressions() -> None:
    # The rule context and test are trivial, so expression evaluation alone
    # might never spend a scheduler step.  Driver candidate/rule/test work must
    # still be charged to the shared execution ledger.
    schema = compile_schematron(TWO_ASSERTS)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            b"<root/>",
            limits=SchematronValidationLimits(
                max_outcomes=None, execution=ExecutionLimits(max_steps=1)
            ),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_steps")
    assert caught.value.configured == 1
    assert caught.value.observed == 2


def test_max_documents_includes_admitted_subordinate_loads(tmp_path: Path) -> None:
    (tmp_path / "sub1.xml").write_text("<root><item/></root>", encoding="utf-8")
    (tmp_path / "sub2.xml").write_text("<root><item/></root>", encoding="utf-8")
    main = tmp_path / "main.xml"
    main.write_text("<root><item/></root>", encoding="utf-8")
    schema = compile_schematron(DOCUMENTS_SCHEMA)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            main,
            limits=SchematronValidationLimits(execution=ExecutionLimits(max_documents=1)),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_documents")
    assert (caught.value.configured, caught.value.observed) == (1, 2)


def test_report_retention_and_execution_budgets_are_independent(tmp_path: Path) -> None:
    (tmp_path / "sub1.xml").write_text("<root><item/></root>", encoding="utf-8")
    (tmp_path / "sub2.xml").write_text("<root><item/></root>", encoding="utf-8")
    main = tmp_path / "main.xml"
    main.write_text("<root><item/></root>", encoding="utf-8")
    schema = compile_schematron(DOCUMENTS_SCHEMA)
    instance = main

    # Outcome retention exhausted while the execution ledger is generous.
    with pytest.raises(SchematronLimitError) as outcomes:
        schema.validate(
            instance,
            limits=SchematronValidationLimits(
                max_outcomes=0, execution=ExecutionLimits(max_steps=1_000, max_documents=10)
            ),
        )
    assert outcomes.value.budget == "max_outcomes"

    # Execution exhausted while outcome retention is generous.
    with pytest.raises(SchematronLimitError) as steps:
        schema.validate(
            instance,
            limits=SchematronValidationLimits(
                max_outcomes=100, execution=ExecutionLimits(max_steps=1)
            ),
        )
    assert steps.value.budget == "max_steps"

    # Both unlimited: the same schema and instance validate fully.
    report = schema.validate(instance)
    assert [outcome.document_uri for outcome in report.outcomes] == [
        main.resolve().as_uri(),
        (tmp_path / "sub1.xml").resolve().as_uri(),
        (tmp_path / "sub2.xml").resolve().as_uri(),
    ]


def test_limit_failure_never_returns_a_partial_report() -> None:
    schema = compile_schematron(TWO_ASSERTS)
    reported: list[object] = []

    with pytest.raises(SchematronLimitError):
        reported.append(
            schema.validate(
                b"<root/>",
                limits=SchematronValidationLimits(
                    max_outcomes=1, execution=ExecutionLimits(max_steps=100)
                ),
            )
        )

    assert reported == []


VISITED_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule id="r" context="/root" visit-each="item">
      <assert id="a" test="true()"/>
    </rule>
  </pattern>
</schema>"""
).encode()

VISITED_REPORT_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule id="r" context="/root" visit-each="item">
      <report id="rep" test="true()"/>
    </rule>
  </pattern>
</schema>"""
).encode()

# One driver charge each, in evaluation order, for the supplied root element:
#   1 candidate inspection, 1 rule match, 1 visit-each evaluation, then
#   1 visited-item inspection followed by 1 charge per check for each item.
# The root-only instance has no further candidates after the firing.
_CANDIDATE_STEP = 1
_RULE_MATCH_STEP = 1
_VISIT_EACH_STEP = 1
_VISITED_ITEM_STEP = 1
_CHECK_STEP = 1
_STEPS_BEFORE_ITEMS = _CANDIDATE_STEP + _RULE_MATCH_STEP + _VISIT_EACH_STEP


@pytest.mark.parametrize(
    ("xml", "max_steps", "raises", "observed"),
    [
        # No items: the empty sequence is reached exactly at the bound.
        ("<root/>", _STEPS_BEFORE_ITEMS, False, None),
        # First item's inspection fits; its check is the next charge.
        (
            "<root><item/></root>",
            _STEPS_BEFORE_ITEMS + _VISITED_ITEM_STEP,
            True,
            _STEPS_BEFORE_ITEMS + _VISITED_ITEM_STEP + _CHECK_STEP,
        ),
        # Both item inspections fit; the second item's check crosses.
        (
            "<root><item/><item/></root>",
            _STEPS_BEFORE_ITEMS + 2 * _VISITED_ITEM_STEP + _CHECK_STEP,
            True,
            _STEPS_BEFORE_ITEMS + 2 * _VISITED_ITEM_STEP + 2 * _CHECK_STEP,
        ),
    ],
)
def test_visit_each_items_are_charged_to_max_steps(
    xml: str, max_steps: int, raises: bool, observed: int | None
) -> None:
    schema = compile_schematron(VISITED_SCHEMA)
    instance = XdmDocument.parse(xml.encode()).root_element
    limits = SchematronValidationLimits(execution=ExecutionLimits(max_steps=max_steps))

    if raises:
        with pytest.raises(SchematronLimitError) as caught:
            schema.validate(instance, limits=limits)
        assert (caught.value.stage, caught.value.budget) == ("validate", "max_steps")
        assert caught.value.configured == max_steps
        assert caught.value.observed == observed
    else:
        report = schema.validate(instance, limits=limits)
        assert report.fired_rules[0].visited_count == 0
        assert report.fired_rules[0].visited_preview == ()
        assert report.outcomes == ()


@pytest.mark.parametrize(
    ("max_outcomes", "raises", "observed"),
    [
        (0, True, 1),
        (1, True, 2),
        (2, False, None),
    ],
)
def test_visit_each_outcomes_are_charged_to_max_outcomes(
    max_outcomes: int, raises: bool, observed: int | None
) -> None:
    schema = compile_schematron(VISITED_REPORT_SCHEMA)
    instance = XdmDocument.parse(b"<root><item/><item/></root>").root_element
    limits = SchematronValidationLimits(max_outcomes=max_outcomes)

    if raises:
        with pytest.raises(SchematronLimitError) as caught:
            schema.validate(instance, limits=limits)
        assert (caught.value.stage, caught.value.budget) == ("validate", "max_outcomes")
        assert caught.value.observed == observed
    else:
        report = schema.validate(instance, limits=limits)
        assert len(report.outcomes) == 2


PHASE_WHEN_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <phase id="never" when="false()"><active pattern="p"/></phase>
  <phase id="also-never" when="false()"><active pattern="q"/></phase>
  <pattern id="p"><rule context="/root"><report id="r" test="true()"/></rule></pattern>
  <pattern id="q"><rule context="/root"><report id="qr" test="true()"/></rule></pattern>
</schema>"""
).encode()

PHASE_FROM_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <phase id="ph" from="/root"><active pattern="p"/></phase>
  <pattern id="p"><rule context="b"><report id="r" test="true()"/></rule></pattern>
</schema>"""
).encode()

PHASE_GROUP_SCHEMA = (
    f"""<schema xmlns="{NS}">
  <phase id="ph" from="/root/a"><active pattern="g"/></phase>
  <group id="g">
    <rule context="b"><report id="r1" test="true()"/></rule>
    <rule context="b"><report id="r2" test="true()"/></rule>
  </group>
</schema>"""
).encode()


def test_phase_when_is_charged_to_max_steps() -> None:
    schema = compile_schematron(PHASE_WHEN_SCHEMA)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            b"<root/>",
            phase="#ANY",
            limits=SchematronValidationLimits(execution=ExecutionLimits(max_steps=1)),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_steps")
    assert (caught.value.configured, caught.value.observed) == (1, 2)

    report = schema.validate(
        b"<root/>",
        phase="#ANY",
        limits=SchematronValidationLimits(execution=ExecutionLimits(max_steps=100)),
    )
    assert [pattern.pattern_id for pattern in report.active_patterns] == ["p", "q"]
    assert [outcome.check_id for outcome in report.outcomes] == ["r", "qr"]


def test_phase_from_is_charged_to_max_steps() -> None:
    schema = compile_schematron(PHASE_FROM_SCHEMA)
    instance = XdmDocument.parse(b"<root/>")

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            instance,
            phase="ph",
            limits=SchematronValidationLimits(execution=ExecutionLimits(max_steps=1)),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_steps")
    assert (caught.value.configured, caught.value.observed) == (1, 2)

    report = schema.validate(
        instance,
        phase="ph",
        limits=SchematronValidationLimits(execution=ExecutionLimits(max_steps=10)),
    )
    assert report.active_patterns[0].roots == (instance.root_element,)
    assert report.outcomes == ()


def test_from_group_outcomes_are_charged_to_max_outcomes() -> None:
    schema = compile_schematron(PHASE_GROUP_SCHEMA)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            b"<root><a><b/></a></root>",
            phase="ph",
            limits=SchematronValidationLimits(max_outcomes=1),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_outcomes")
    assert (caught.value.configured, caught.value.observed) == (1, 2)


def test_from_does_not_bypass_the_subordinate_document_budget(tmp_path: Path) -> None:
    (tmp_path / "sub1.xml").write_text("<root><a/></root>", encoding="utf-8")
    (tmp_path / "sub2.xml").write_text("<root><a/></root>", encoding="utf-8")
    main = tmp_path / "main.xml"
    main.write_text("<root><a/></root>", encoding="utf-8")
    schema = compile_schematron(
        f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <phase id="ph" from="/root/a"><active pattern="p"/></phase>
  <pattern id="p" documents="('sub1.xml', 'sub2.xml')">
    <rule context="a"><report id="r" test="true()"/></rule>
  </pattern>
</schema>""".encode()
    )

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(
            main,
            phase="ph",
            limits=SchematronValidationLimits(execution=ExecutionLimits(max_documents=1)),
        )

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_documents")
    assert (caught.value.configured, caught.value.observed) == (1, 2)


SEQUENCE_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <pattern id="p">
    <rule context="/root" visit-each="1 to 10000">
      <report id="r" test="true()"/>
    </rule>
  </pattern>
</schema>"""
).encode()


def test_a_large_visit_each_is_bounded_before_any_item_work() -> None:
    schema = compile_schematron(SEQUENCE_SCHEMA)

    # max_outcomes=0 would fail on the first item if the driver traversed the
    # sequence; the sequence bound must fire first, before per-item checks.
    limits = SchematronValidationLimits(max_outcomes=0, max_sequence_items=5)
    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(b"<root/>", limits=limits)

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_sequence_items")
    assert (caught.value.configured, caught.value.observed) == (5, 10000)


def test_a_visit_each_preview_is_bounded_without_a_limit() -> None:
    from pyxsd.schematron.model import VISITED_PREVIEW_LIMIT

    schema = compile_schematron(SEQUENCE_SCHEMA.replace(b"10000", b"25"))

    report = schema.validate(b"<root/>")

    fired = report.fired_rules[0]
    assert fired.visited_count == 25
    assert len(fired.visited_preview) == VISITED_PREVIEW_LIMIT
    assert [outcome.visited_ordinal for outcome in report.outcomes] == list(range(25))

    payload = __import__("json").loads(report.to_json())
    fired_json = payload["fired_rules"][0]
    assert fired_json["visited_count"] == 25
    assert len(fired_json["visited_preview"]) == VISITED_PREVIEW_LIMIT
    assert fired_json["visited_truncated"] is True


PARAMETER_SEQUENCE_SCHEMA = (
    f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <param name="all" value="1 to 10000"/>
  <pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>
</schema>"""
).encode()


def test_a_schema_parameter_default_sequence_is_bounded() -> None:
    schema = compile_schematron(PARAMETER_SEQUENCE_SCHEMA)

    with pytest.raises(SchematronLimitError) as caught:
        schema.validate(b"<root/>", limits=SchematronValidationLimits(max_sequence_items=5))

    assert (caught.value.stage, caught.value.budget) == ("validate", "max_sequence_items")
    assert (caught.value.configured, caught.value.observed) == (5, 10000)


def test_max_sequence_items_validates_its_configuration() -> None:
    with pytest.raises(ValueError, match="max_sequence_items"):
        SchematronValidationLimits(max_sequence_items=-1)  # type: ignore[arg-type]
