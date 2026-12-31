import pickle
from dataclasses import asdict

import pytest

from pyxsd.dtd.errors import DTDLimitError
from pyxsd.dtd.limits import DTDLimits, _Budget, new_dtd_report

DEFAULTS = {
    "max_declarations": 100_000,
    "max_content_model_nodes": 200_000,
    "max_content_model_depth": 1_000,
    "max_entity_depth": 64,
    "max_entity_expansions": 1_000_000,
    "max_expanded_bytes": 268_435_456,
    "max_expanded_characters": 67_108_864,
    "max_validation_steps": 10_000_000,
    "max_diagnostics": 1_000,
    "max_message_bytes": 4_096,
}


def test_dtd_limit_defaults_survive_pickling():
    assert asdict(pickle.loads(pickle.dumps(DTDLimits()))) == DEFAULTS
    assert asdict(DTDLimits.unlimited()) == dict.fromkeys(DEFAULTS)


@pytest.mark.parametrize("value", [0, -1, 1.5, True])
def test_dtd_limits_require_positive_integers(value):
    with pytest.raises(ValueError, match="max_entity_depth"):
        DTDLimits(max_entity_depth=value)


def test_cumulative_budget_accepts_boundary_and_charges_each_unit():
    budget = _Budget(DTDLimits(max_declarations=2), stage="grammar")
    budget.consume("max_declarations")
    budget.consume("max_declarations", 1)
    with pytest.raises(DTDLimitError) as raised:
        budget.consume("max_declarations")
    assert raised.value.stage == "grammar"
    assert raised.value.configured == 2
    assert raised.value.observed == 3


def test_observed_budget_checks_depth_without_accumulating():
    budget = _Budget(DTDLimits(max_entity_depth=2), stage="instance")
    budget.observe("max_entity_depth", 2)
    budget.observe("max_entity_depth", 2)
    with pytest.raises(DTDLimitError) as raised:
        budget.observe("max_entity_depth", 3)
    assert raised.value.budget == "max_entity_depth"


def test_one_unlimited_budget_leaves_other_budgets_enforced():
    limits = DTDLimits(max_entity_depth=None, max_declarations=1)
    budget = _Budget(limits, stage="grammar")
    budget.observe("max_entity_depth", 10_000)
    with pytest.raises(DTDLimitError):
        budget.consume("max_declarations", 2)


def test_report_keeps_verdict_when_findings_are_suppressed():
    report = new_dtd_report(DTDLimits(max_diagnostics=1, max_message_bytes=4))
    assert report.diagnostics_complete is True
    report.add_warning("note", code="dtd-warning")
    report.add_error("undeclared name", code="dtd-undeclared")
    assert report.has_errors
    assert report.error_count == 1
    assert report.suppressed_count == 1
    assert report.diagnostics_complete is False
    assert report.to_dict()["diagnostics_complete"] is False
    assert [issue.message for issue in report] == ["note"]


def test_truncated_message_marks_diagnostic_evidence_incomplete():
    report = new_dtd_report(DTDLimits(max_message_bytes=4))
    report.add_error("undeclared name", code="dtd-undeclared")
    assert len(report.errors[0].message.encode("utf-8")) <= 4
    assert report.diagnostics_complete is False
    assert report.suppressed_count == 0
    assert report.has_errors
