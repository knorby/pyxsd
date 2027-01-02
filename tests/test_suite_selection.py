"""Functional test-suite selection shared by development and CI."""

from __future__ import annotations

import os
import runpy
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

import pytest
from scripts import test_suite
from scripts.test_suite import (
    CI_GROUPS,
    DEFAULT_SUITE_TIMEOUT_SECONDS,
    SUITE_TIMEOUT_ENV,
    TIMEOUT_EXIT_CODE,
    base_test_files,
    files_for_ci_group,
    files_for_suites,
    main,
    suite_for,
    validate_coverage_data,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEVELOPMENT_SUITES = (
    "core",
    "xslt-engine",
    "xslt-operations",
    "xpath",
    "relaxng",
    "schemaless",
    "integrations",
    "examples",
    "conformance",
)


def test_ci_groups_match_the_approved_layout() -> None:
    assert CI_GROUPS == {
        "core": ("core",),
        "xslt-engine": ("xslt-engine",),
        "xslt-operations": ("xslt-operations", "xpath"),
        "relaxng-schema": ("relaxng",),
        "relaxng-patterns": ("relaxng",),
        "relaxng-instances": ("relaxng",),
        "data": ("schemaless", "integrations"),
        "examples": ("examples", "conformance"),
    }


@pytest.mark.parametrize(
    "path",
    [
        "tests/xslt/test_ci_parallel.py",
        "tests/xslt/test_limits.py",
        "tests/xslt/test_recovery_grouping_counts.py",
        "tests/xslt/test_scheduler.py",
        "tests/test_xslt_suite.py",
    ],
)
def test_xslt_operational_boundary(path: str) -> None:
    assert suite_for(path) == "xslt-operations"


@pytest.mark.parametrize(
    "path",
    [
        "tests/xslt/test_processor.py",
        "tests/xslt/test_templates.py",
        "tests/xslt/test_functions.py",
    ],
)
def test_xslt_engine_boundary(path: str) -> None:
    assert suite_for(path) == "xslt-engine"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/xpath/test_regex_cache.py", "xpath"),
        ("tests/xdm/test_schema_graph.py", "xpath"),
        ("tests/test_xpath_api.py", "xpath"),
        ("tests/test_sequence_type_matching.py", "xpath"),
        ("tests/relaxng/test_catalog.py", "relaxng"),
        ("tests/test_relaxng_schema.py", "relaxng"),
        ("tests/schemaless/test_mapping.py", "schemaless"),
        ("tests/conformance/test_fetch.py", "conformance"),
        ("tests/test_conformance_runner.py", "conformance"),
        ("tests/xinclude/test_xinclude_conformance.py", "conformance"),
        ("tests/test_arrow_integration.py", "integrations"),
        ("tests/test_projection_plan.py", "integrations"),
        ("tests/test_example_applications.py", "examples"),
        ("tests/test_application_server.py", "examples"),
    ],
)
def test_special_directory_and_root_suites(path: str, expected: str) -> None:
    assert suite_for(path) == expected


def test_unknown_root_test_defaults_to_core() -> None:
    assert suite_for("tests/test_previously_unknown_area.py") == "core"


def test_base_files_are_partitioned_exactly_once() -> None:
    base_files = base_test_files(PROJECT_ROOT)
    assigned = [
        path for suite in DEVELOPMENT_SUITES for path in files_for_suites((suite,), PROJECT_ROOT)
    ]

    assert len(assigned) == len(set(assigned))
    assert set(assigned) == set(base_files)
    assert all(not path.startswith("tests/mcp/") for path in base_files)
    assert all("corpus" not in Path(path).parts for path in base_files)

    ci_assigned = [path for group in CI_GROUPS for path in files_for_ci_group(group, PROJECT_ROOT)]
    assert len(ci_assigned) == len(set(ci_assigned))
    assert set(ci_assigned) == set(base_files)


def test_files_for_multiple_suites_is_sorted_and_duplicate_free() -> None:
    selected = files_for_suites(("integrations", "schemaless", "integrations"), PROJECT_ROOT)

    assert selected == sorted(set(selected))
    assert selected == sorted(
        set(files_for_suites(("integrations",), PROJECT_ROOT))
        | set(files_for_suites(("schemaless",), PROJECT_ROOT))
    )


class _FakeProcess:
    def __init__(self, pid: int = 4242, returncode: int = 0) -> None:
        self.pid = pid
        self.returncode = returncode
        self.wait_timeouts: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        return self.returncode


def _record_subprocess(
    monkeypatch: pytest.MonkeyPatch, returncode: int = 0
) -> list[tuple[list[str], dict[str, str], _FakeProcess]]:
    calls: list[tuple[list[str], dict[str, str], _FakeProcess]] = []

    def popen(command: list[str], *, env: dict[str, str], **_kwargs: object) -> _FakeProcess:
        process = _FakeProcess(returncode=returncode)
        calls.append((command, env, process))
        return process

    monkeypatch.setattr(test_suite.subprocess, "Popen", popen)
    return calls


def test_main_forwards_pytest_arguments_and_exit_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_subprocess(monkeypatch, returncode=17)

    result = main(["xpath", "--", "-q", "-k", "cache"])

    assert result == 17
    command, _environment, process = calls[0]
    assert command[:3] == [sys.executable, "-m", "pytest"]
    assert command[3:-3] == files_for_suites(("xpath",), PROJECT_ROOT)
    assert command[-3:] == ["-q", "-k", "cache"]
    assert process.wait_timeouts == [DEFAULT_SUITE_TIMEOUT_SECONDS]


def test_main_all_expands_to_every_development_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_subprocess(monkeypatch)

    assert main(["all", "--", "-q"]) == 0

    command, _environment, _process = calls[0]
    assert command[3:-1] == base_test_files(PROJECT_ROOT)
    assert command[-1] == "-q"


@pytest.mark.parametrize("group", ["data", "examples", "xslt-operations"])
def test_main_ci_group_uses_the_shared_mapping(monkeypatch: pytest.MonkeyPatch, group: str) -> None:
    calls = _record_subprocess(monkeypatch)

    assert main(["--ci-group", group, "--", "-q"]) == 0

    command, _environment, _process = calls[0]
    assert command[3:-1] == files_for_ci_group(group, PROJECT_ROOT)


@pytest.mark.parametrize(
    ("selection", "relaxng_enabled"),
    [(["core"], False), (["relaxng"], True), (["all"], True)],
)
def test_main_enables_relaxng_only_when_selected(
    monkeypatch: pytest.MonkeyPatch, selection: list[str], relaxng_enabled: bool
) -> None:
    monkeypatch.delenv("PYXSD_RUN_RELAXNG", raising=False)
    calls = _record_subprocess(monkeypatch)

    assert main(selection) == 0

    _command, environment, _process = calls[0]
    assert ("PYXSD_RUN_RELAXNG" in environment) is relaxng_enabled
    if relaxng_enabled:
        assert environment["PYXSD_RUN_RELAXNG"] == "1"


@pytest.mark.parametrize(
    ("selection", "schematron_enabled"),
    [
        (["core"], True),
        (["relaxng"], False),
        (["all"], True),
        (["--ci-group", "core"], True),
        (["--ci-group", "data"], False),
    ],
)
def test_main_enables_schematron_only_when_core_is_selected(
    monkeypatch: pytest.MonkeyPatch, selection: list[str], schematron_enabled: bool
) -> None:
    monkeypatch.delenv("PYXSD_RUN_SCHEMATRON", raising=False)
    calls = _record_subprocess(monkeypatch)

    assert main(selection) == 0

    _command, environment, _process = calls[0]
    assert ("PYXSD_RUN_SCHEMATRON" in environment) is schematron_enabled
    if schematron_enabled:
        assert environment["PYXSD_RUN_SCHEMATRON"] == "1"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["all", "core"],
        ["--ci-group", "data", "core"],
        ["unknown"],
        ["--ci-group", "unknown"],
    ],
)
def test_main_rejects_missing_mixed_or_unknown_selections(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        main(argv)

    assert error.value.code == 2


@pytest.mark.parametrize(
    ("argv", "env_timeout", "expected"),
    [
        (["xpath"], "120", 120.0),
        (["xpath", "--suite-timeout", "2.5"], "120", 2.5),
    ],
)
def test_main_resolves_suite_timeout_from_cli_and_environment(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    env_timeout: str,
    expected: float,
) -> None:
    monkeypatch.setenv(SUITE_TIMEOUT_ENV, env_timeout)
    calls = _record_subprocess(monkeypatch)

    assert main(argv) == 0

    assert calls[0][2].wait_timeouts == [expected]


def test_main_defaults_suite_timeout_without_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SUITE_TIMEOUT_ENV, raising=False)
    calls = _record_subprocess(monkeypatch)

    assert main(["xpath"]) == 0

    assert calls[0][2].wait_timeouts == [DEFAULT_SUITE_TIMEOUT_SECONDS]


@pytest.mark.parametrize("env_timeout", ["abc", "-1", "inf", "nan"])
def test_main_rejects_invalid_suite_timeout(
    monkeypatch: pytest.MonkeyPatch, env_timeout: str
) -> None:
    monkeypatch.setenv(SUITE_TIMEOUT_ENV, env_timeout)

    with pytest.raises(SystemExit) as error:
        main(["xpath"])

    assert error.value.code == 2


def test_main_disables_runner_timeout_with_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def call(command: list[str], *, env: dict[str, str]) -> int:
        calls.append((command, env))
        return 23

    monkeypatch.setattr(test_suite.subprocess, "call", call)
    monkeypatch.setattr(
        test_suite.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("Popen should not run without a timeout"),
    )

    assert main(["xpath", "--suite-timeout", "0"]) == 23

    command, _environment = calls[0]
    assert command[:3] == [sys.executable, "-m", "pytest"]


@pytest.mark.parametrize("exits_on_sigterm", [True, False])
def test_run_pytest_terminates_process_tree_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exits_on_sigterm: bool,
) -> None:
    class Process:
        pid = 9876

        def __init__(self) -> None:
            self.waits: list[float | None] = []

        def wait(self, timeout: float | None = None) -> int:
            self.waits.append(timeout)
            if len(self.waits) == 1:
                raise subprocess.TimeoutExpired("pytest", timeout or 0)
            if len(self.waits) == 2 and not exits_on_sigterm:
                raise subprocess.TimeoutExpired("pytest", timeout or 0)
            return 0

    process = Process()
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(test_suite.subprocess, "Popen", lambda *_a, **_k: process)
    monkeypatch.setattr(
        test_suite.os,
        "killpg",
        lambda pid, sig: signals.append((pid, sig)),
    )

    result = test_suite._run_pytest(["pytest"], {}, 0.25, grace_seconds=1.0)

    assert result == TIMEOUT_EXIT_CODE
    assert signals == [(9876, signal.SIGTERM), (9876, signal.SIGKILL)]
    assert process.waits == [0.25, 1.0, None]
    assert f"{SUITE_TIMEOUT_ENV}=0" in capsys.readouterr().err


def test_signal_process_group_ignores_missing_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def killpg(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(test_suite.os, "killpg", killpg)

    test_suite._signal_process_group(cast(subprocess.Popen[bytes], _FakeProcess()), signal.SIGTERM)


def test_terminate_process_tree_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    class Process:
        killed = False
        waited = False

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            self.waited = True
            return 1

    process = Process()
    monkeypatch.setattr(test_suite, "_WINDOWS", True)

    test_suite._terminate_process_tree(cast(subprocess.Popen[bytes], process), 1.0)

    assert process.killed is True
    assert process.waited is True


def test_run_pytest_uses_windows_process_group_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    class Process:
        def wait(self, timeout: float | None = None) -> int:
            recorded["wait_timeout"] = timeout
            return 5

    def popen(_command: list[str], **kwargs: object) -> Process:
        recorded.update(kwargs)
        return Process()

    monkeypatch.setattr(test_suite, "_WINDOWS", True)
    monkeypatch.setattr(test_suite.subprocess, "Popen", popen)

    assert test_suite._run_pytest(["pytest"], {}, 10.0) == 5

    assert recorded == {
        "env": {},
        "start_new_session": False,
        "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        "wait_timeout": 10.0,
    }


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group termination")
def test_run_pytest_timeout_kills_real_process_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = tmp_path / "hang.py"
    pgid_file = tmp_path / "pgid"
    script.write_text(
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"with open({str(pgid_file)!r}, 'w') as stream:\n"
        "    stream.write(str(os.getpgrp()))\n"
        "time.sleep(60)\n"
    )

    result = test_suite._run_pytest(
        [sys.executable, str(script)],
        os.environ.copy(),
        1.0,
        grace_seconds=0.1,
    )

    assert result == TIMEOUT_EXIT_CODE
    pgid = int(pgid_file.read_text())
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"process group {pgid} survived the suite deadline")
    assert f"{SUITE_TIMEOUT_ENV}=0" in capsys.readouterr().err


def test_validate_coverage_data_accepts_all_ci_groups(tmp_path: Path) -> None:
    for group in CI_GROUPS:
        (tmp_path / f".coverage.{group}").touch()

    assert validate_coverage_data(tmp_path) is None


@pytest.mark.parametrize(
    ("missing", "extra"),
    [("relaxng-schema", None), (None, "foreign"), ("relaxng-schema", "foreign")],
)
def test_validate_coverage_data_rejects_missing_and_extra_files(
    tmp_path: Path, missing: str | None, extra: str | None
) -> None:
    for group in CI_GROUPS:
        if group != missing:
            (tmp_path / f".coverage.{group}").touch()
    if extra is not None:
        (tmp_path / f".coverage.{extra}").touch()

    with pytest.raises(RuntimeError) as error:
        validate_coverage_data(tmp_path)

    message = str(error.value)
    if missing is not None:
        assert f".coverage.{missing}" in message
    if extra is not None:
        assert f".coverage.{extra}" in message


def test_module_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_subprocess(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["test_suite.py", "xpath", "--", "-q"])

    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(PROJECT_ROOT / "scripts" / "test_suite.py"), run_name="__main__")

    assert error.value.code == 0
    assert calls[0][0][-1] == "-q"
