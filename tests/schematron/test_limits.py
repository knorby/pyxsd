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
    SchematronValidationLimits,
)
from pyxsd.schematron import (
    compile as compile_schematron,
)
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
