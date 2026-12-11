"""Optional Jing differential execution (D4 Task 9).

The real differential runs only when ``PYXSD_JING`` names an explicit
Jing executable. A local fake executable implementing the same
``[exe, script]`` / ``[exe, script, instance]`` exit-code contract
(0 = loads/valid, 1 = script rejected/invalid, other = operational,
mirroring Jing's ``Driver``) exercises every classification branch
without Java.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from jing_runner import (
    JingCase,
    JingInstance,
    JingOutcome,
    compare_outcomes,
    configured_jing_executable,
    load_cases,
    run_case,
    run_jing_case,
)

CORPUS = Path(__file__).parent / "corpus" / "nvdltest.xml"

FAKE_JING = """#!/usr/bin/env python3
import sys
import time
from xml.etree import ElementTree as ET

args = sys.argv[1:]
script = open(args[0], "rb").read()
if b"needs-resource" in script:
    from pathlib import Path
    if not (Path(args[0]).parent / "needed.rng").is_file():
        sys.exit(3)
if b"crash-script" in script:
    sys.exit(3)
if b"bad-script" in script:
    print("fake jing: script rejected", file=sys.stderr)
    sys.exit(1)
if len(args) == 1:
    sys.exit(0)
root = ET.fromstring(open(args[1], "rb").read())
local = root.tag.rsplit("}", 1)[-1]
if local == "valid":
    sys.exit(0)
if local == "invalid":
    sys.exit(1)
if local == "sleep":
    time.sleep(30)
    sys.exit(0)
if local == "crash":
    sys.exit(3)
sys.exit(2)
"""


@pytest.fixture
def fake_jing(tmp_path) -> Path:
    path = tmp_path / "fake-jing"
    path.write_text(FAKE_JING, encoding="utf-8")
    path.chmod(0o755)
    return path


def _case(*, script: bytes = b"<rules/>", instances=(), resources=()) -> JingCase:
    return JingCase(
        index=0,
        name="case-00",
        script_expected="correct",
        script=script,
        resources=tuple(resources),
        instances=tuple(instances),
    )


def _instance(expected: str, xml: bytes) -> JingInstance:
    return JingInstance(name=f"case-00/{expected}/0", expected=expected, xml=xml)


def test_configured_jing_executable_reads_environment(monkeypatch):
    monkeypatch.delenv("PYXSD_JING", raising=False)
    assert configured_jing_executable() is None
    monkeypatch.setenv("PYXSD_JING", "/opt/jing/bin/jing")
    assert configured_jing_executable() == Path("/opt/jing/bin/jing")


def test_jing_case_matches_offline_verdicts(fake_jing):
    case = _case(instances=(_instance("valid", b"<valid/>"), _instance("invalid", b"<invalid/>")))
    outcome = run_jing_case(fake_jing, case)
    assert outcome.script_outcome == "correct"
    assert outcome.instance_outcomes == ("valid", "invalid")
    offline = JingOutcome("case-00", "correct", ("valid", "invalid"))
    assert compare_outcomes(offline, outcome) == ()


def test_jing_case_writes_named_resources_beside_script(fake_jing):
    case = _case(
        script=b"<rules><!-- needs-resource --></rules>",
        resources=(("needed.rng", b"<grammar/>"),),
        instances=(_instance("valid", b"<valid/>"),),
    )
    outcome = run_jing_case(fake_jing, case)
    assert outcome.script_outcome == "correct"
    assert outcome.instance_outcomes == ("valid",)


def test_jing_case_classifies_script_error_and_operational(fake_jing):
    rejected = run_jing_case(fake_jing, _case(script=b"<rules><!-- bad-script --></rules>"))
    assert rejected.script_outcome == "script-error"
    assert rejected.instance_outcomes == ()

    crashed = run_jing_case(fake_jing, _case(script=b"<rules><!-- crash-script --></rules>"))
    assert crashed.script_outcome == "operational"
    assert crashed.instance_outcomes == ()

    missing = run_jing_case(Path("/nonexistent/fake-jing"), _case())
    assert missing.script_outcome == "operational"
    assert missing.instance_outcomes == ()


def test_jing_case_classifies_instance_operational_and_malformed(fake_jing):
    case = _case(
        instances=(
            _instance("valid", b"<crash/>"),
            _instance("valid", b"<mystery/>"),
            _instance("valid", b"<valid"),
        )
    )
    outcome = run_jing_case(fake_jing, case)
    assert outcome.script_outcome == "correct"
    assert outcome.instance_outcomes == ("operational", "operational", "operational")
    assert "malformed" in outcome.detail


def test_jing_case_timeout_is_operational(fake_jing):
    case = _case(instances=(_instance("valid", b"<sleep/>"),))
    outcome = run_jing_case(fake_jing, case, timeout=1.0)
    assert outcome.instance_outcomes == ("operational",)
    assert "TimeoutExpired" in outcome.detail


def test_compare_outcomes_reports_each_mismatch_kind():
    offline = JingOutcome("case-00", "correct", ("valid", "invalid"))
    assert compare_outcomes(offline, JingOutcome("case-99", "correct", ("valid", "invalid"))) == (
        "case 'case-00' != 'case-99'",
    )
    script = compare_outcomes(offline, JingOutcome("case-00", "script-error", ()))
    assert script == (
        "case-00: script outcome 'script-error' != offline 'correct'",
        "case-00: instance count 0 != offline 2",
    )
    verdict = compare_outcomes(offline, JingOutcome("case-00", "correct", ("invalid", "invalid")))
    assert verdict == ("case-00: instance 0 outcome 'invalid' != offline 'valid'",)
    shorter = compare_outcomes(offline, JingOutcome("case-00", "correct", ("valid",)))
    assert shorter == ("case-00: instance count 1 != offline 2",)


def test_environment_configured_fake_jing_matches_offline(monkeypatch, fake_jing):
    monkeypatch.setenv("PYXSD_JING", str(fake_jing))
    executable = configured_jing_executable()
    assert executable is not None
    case = _case(instances=(_instance("valid", b"<valid/>"), _instance("invalid", b"<invalid/>")))
    offline = JingOutcome("case-00", "correct", ("valid", "invalid"))
    assert compare_outcomes(offline, run_jing_case(executable, case)) == ()


def test_jing_differential_against_configured_executable():
    executable = configured_jing_executable()
    if executable is None:
        pytest.skip(
            "PYXSD_JING is not set; the offline Jing corpus in test_jing.py "
            "still runs every pinned expectation"
        )
    for case in load_cases(CORPUS):
        mismatches = compare_outcomes(run_case(case), run_jing_case(executable, case))
        assert mismatches == (), f"{case.name}: {mismatches}"
