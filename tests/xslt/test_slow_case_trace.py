"""The opt-in slow-case trace reports wall and CPU without changing verdicts."""

from __future__ import annotations

import pytest
from tests.xslt.suite import _trace_slow_case


def test_slow_case_trace_is_opt_in(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYXSD_XSLT_TRACE_SLOW", raising=False)
    _trace_slow_case("gate/case-001", 9.0, 1.0, "pass")
    assert capsys.readouterr().err == ""


def test_slow_case_trace_reports_at_or_above_the_threshold(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYXSD_XSLT_TRACE_SLOW", "2")
    _trace_slow_case("gate/case-001", 1.999, 1.0, "pass")
    assert capsys.readouterr().err == ""

    _trace_slow_case("gate/case-001", 2.0, 0.5, "pass")
    assert capsys.readouterr().err == (
        "[slow case] gate/case-001 wall=2.000s cpu=0.500s outcome=pass\n"
    )


@pytest.mark.parametrize("value", ["", "not-a-number", "0", "-1"])
def test_slow_case_trace_ignores_an_unusable_threshold(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    monkeypatch.setenv("PYXSD_XSLT_TRACE_SLOW", value)
    _trace_slow_case("gate/case-001", 9.0, 1.0, "timeout")
    assert capsys.readouterr().err == ""
