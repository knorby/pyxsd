"""Functional test-suite selection shared by development and CI."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

import pytest
from scripts import test_suite
from scripts.test_suite import (
    CI_GROUPS,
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
        ("tests/test_arrow_integration.py", "integrations"),
        ("tests/test_projection_plan.py", "integrations"),
        ("tests/test_musicxml_examples.py", "examples"),
        ("tests/test_bpmn_server.py", "examples"),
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


def _record_subprocess(
    monkeypatch: pytest.MonkeyPatch, returncode: int = 0
) -> list[tuple[list[str], dict[str, str]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def call(command: list[str], *, env: dict[str, str]) -> int:
        calls.append((command, env))
        return returncode

    monkeypatch.setattr(test_suite.subprocess, "call", call)
    return calls


def test_main_forwards_pytest_arguments_and_exit_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_subprocess(monkeypatch, returncode=17)

    result = main(["xpath", "--", "-q", "-k", "cache"])

    assert result == 17
    command, _environment = calls[0]
    assert command[:3] == [sys.executable, "-m", "pytest"]
    assert command[3:-3] == files_for_suites(("xpath",), PROJECT_ROOT)
    assert command[-3:] == ["-q", "-k", "cache"]


def test_main_all_expands_to_every_development_suite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _record_subprocess(monkeypatch)

    assert main(["all", "--", "-q"]) == 0

    command, _environment = calls[0]
    assert command[3:-1] == base_test_files(PROJECT_ROOT)
    assert command[-1] == "-q"


@pytest.mark.parametrize("group", ["data", "examples", "xslt-operations"])
def test_main_ci_group_uses_the_shared_mapping(monkeypatch: pytest.MonkeyPatch, group: str) -> None:
    calls = _record_subprocess(monkeypatch)

    assert main(["--ci-group", group, "--", "-q"]) == 0

    command, _environment = calls[0]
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

    _command, environment = calls[0]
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

    _command, environment = calls[0]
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
