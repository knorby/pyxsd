import pickle

import pytest

from pyxsd.dtd.errors import (
    DTDError,
    DTDIncompleteError,
    DTDInputError,
    DTDLimitError,
    DTDSyntaxError,
)
from pyxsd.exceptions import PyXSDError
from pyxsd.locations import IssueLocation


@pytest.mark.parametrize(
    ("error_type", "code"),
    [
        (DTDError, "dtd-error"),
        (DTDIncompleteError, "dtd-incomplete"),
        (DTDInputError, "dtd-input"),
        (DTDSyntaxError, "dtd-syntax"),
    ],
)
def test_dtd_input_error_codes(error_type, code):
    error = error_type("Cannot assess input")
    assert isinstance(error, PyXSDError)
    assert error.code == code
    assert error.location is None


def test_dtd_input_error_preserves_custom_evidence_when_pickled():
    location = IssueLocation("inline.xml", ())
    error = DTDInputError("DOCTYPE missing", code="dtd-doctype-required", location=location)
    restored = pickle.loads(pickle.dumps(error))
    assert type(restored) is DTDInputError
    assert str(restored) == "DOCTYPE missing"
    assert restored.code == "dtd-doctype-required"
    assert restored.location == location


def test_dtd_limit_error_preserves_budget_when_pickled():
    error = DTDLimitError(stage="instance", budget="max_entity_depth", configured=1, observed=2)
    restored = pickle.loads(pickle.dumps(error))
    for result in (error, restored):
        assert isinstance(result, DTDError)
        assert result.code == "dtd-limit-exceeded"
        assert result.stage == "instance"
        assert result.budget == "max_entity_depth"
        assert result.configured == 1
        assert result.observed == 2
        assert "max_entity_depth" in str(result)
