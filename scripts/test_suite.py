"""Select pyxsd's functional test suites for development and CI."""

from __future__ import annotations

import argparse
import contextlib
import math
import os
import signal
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SUITE_TIMEOUT_ENV = "PYXSD_SUITE_TIMEOUT"
DEFAULT_SUITE_TIMEOUT_SECONDS = 3600.0
TERMINATION_GRACE_SECONDS = 10.0
TIMEOUT_EXIT_CODE = 124
_WINDOWS = os.name == "nt"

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

CI_GROUPS = {
    "core": ("core",),
    "xslt-engine": ("xslt-engine",),
    "xslt-operations": ("xslt-operations", "xpath"),
    "relaxng-schema": ("relaxng",),
    "relaxng-patterns": ("relaxng",),
    "relaxng-instances": ("relaxng",),
    "data": ("schemaless", "integrations"),
    "examples": ("examples", "conformance"),
}

_XSLT_OPERATIONAL_PREFIXES = (
    "test_assertion",
    "test_baseline",
    "test_benchmarks",
    "test_budget_",
    "test_catalog",
    "test_census",
    "test_ci_",
    "test_compiled_cache",
    "test_concurrency",
    "test_dispositions",
    "test_distribution",
    "test_environment",
    "test_execution_budgets",
    "test_first_corpus_slice",
    "test_limits",
    "test_outcomes",
    "test_pattern_performance",
    "test_recovery_",
    "test_resources",
    "test_runner",
    "test_scheduler",
    "test_selection",
    "test_suite_",
    "test_support",
    "test_xpath_parser_reuse",
)
_XPATH_ROOT_FILES = {"test_xpath_api.py", "test_sequence_type_matching.py"}
# CI scheduling boundary within the development relaxng suite. New modules
# default to the instances group, so extending the schema set cannot lose tests.
_RELAXNG_SCHEMA_FILES = {
    f"test_relaxng_{name}.py"
    for name in (
        "annotations",
        "api",
        "binding",
        "checks",
        "compact_annotations",
        "compact_api",
        "compact_composition",
        "compact_corpus",
        "compact_diagnostics",
        "compact_lexer",
        "compact_parser",
        "compact_source",
        "comparison",
        "composition",
        "conversion",
        "conversion_parity",
        "corpus",
        "deep_derivatives",
        "deep_interleaved_derivatives",
        "derivatives",
        "diagnostics",
        "evidence",
        "evidence_limits",
        "introspection",
        "mutation",
        "names",
        "patterns",
        "recovery",
        "resources",
        "schema",
        "schema_corpus",
        "schema_deep_choice",
        "schema_deep_mixed",
        "simplify",
        "syntax",
        "tree",
    )
}
_RELAXNG_PATTERN_FILES = {
    f"test_relaxng_{name}.py"
    for name in (
        "deep_derivatives",
        "deep_interleaved_derivatives",
        "derivatives",
        "evidence",
        "evidence_limits",
        "patterns",
        "schema_deep_choice",
        "schema_deep_mixed",
        "simplify",
    )
}
_INTEGRATION_TERMS = (
    "integration",
    "projection",
    "pydantic",
    "arrow",
    "dataset",
    "analytics",
    "data_workflows",
    "order_assessment",
    "optional_examples",
)
_EXAMPLE_TERMS = (
    "example",
    "server",
    "healthcare",
    "musicxml",
    "citygml",
    "bpmn",
    "opendrive",
    "xrechnung",
)


def base_test_files(root: Path) -> list[str]:
    """Return every non-MCP, non-corpus test module below *root*."""
    files = []
    for path in (root / "tests").rglob("test_*.py"):
        relative = path.relative_to(root)
        if "corpus" in relative.parts or relative.parts[1] == "mcp":
            continue
        files.append(relative.as_posix())
    return sorted(files)


def suite_for(path: str) -> str:
    """Return the functional development suite owning a relative test *path*."""
    name = path.rsplit("/", 1)[-1]
    if path.startswith("tests/xslt/"):
        if name.startswith(_XSLT_OPERATIONAL_PREFIXES):
            return "xslt-operations"
        return "xslt-engine"
    if name.startswith("test_xslt"):
        return "xslt-operations"
    if path.startswith(("tests/xpath/", "tests/xdm/")) or name in _XPATH_ROOT_FILES:
        return "xpath"
    if path.startswith("tests/relaxng/") or name.startswith("test_relaxng"):
        return "relaxng"
    if path.startswith("tests/conformance/") or name.startswith("test_conformance"):
        return "conformance"
    if path.startswith("tests/schemaless/"):
        return "schemaless"
    if any(term in name for term in _INTEGRATION_TERMS):
        return "integrations"
    if any(term in name for term in _EXAMPLE_TERMS):
        return "examples"
    return "core"


def files_for_suites(suites: Iterable[str], root: Path) -> list[str]:
    """Return the sorted, duplicate-free union of the selected *suites*."""
    selected = set(suites)
    return [path for path in base_test_files(root) if suite_for(path) in selected]


def files_for_ci_group(group: str, root: Path) -> list[str]:
    """Return one CI group's duplicate-free slice of its development suites."""
    files = files_for_suites(CI_GROUPS[group], root)
    if group == "relaxng-patterns":
        return [path for path in files if path.rsplit("/", 1)[-1] in _RELAXNG_PATTERN_FILES]
    if group == "relaxng-schema":
        return [
            path
            for path in files
            if path.rsplit("/", 1)[-1] in _RELAXNG_SCHEMA_FILES - _RELAXNG_PATTERN_FILES
        ]
    if group == "relaxng-instances":
        return [path for path in files if path.rsplit("/", 1)[-1] not in _RELAXNG_SCHEMA_FILES]
    return files


def validate_coverage_data(directory: Path) -> None:
    """Require exactly one coverage data file for every CI group."""
    expected = {f".coverage.{group}" for group in CI_GROUPS}
    actual = {path.name for path in directory.glob(".coverage.*")}
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    problems = []
    if missing:
        problems.append(f"missing: {', '.join(missing)}")
    if unexpected:
        problems.append(f"unexpected: {', '.join(unexpected)}")
    if problems:
        raise RuntimeError(f"incomplete coverage data ({'; '.join(problems)})")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ci-group", choices=tuple(CI_GROUPS))
    parser.add_argument(
        "--suite-timeout",
        type=float,
        metavar="SECONDS",
        help=(
            "terminate the pytest process tree after this many seconds "
            f"(default: ${SUITE_TIMEOUT_ENV} or {DEFAULT_SUITE_TIMEOUT_SECONDS:g}; "
            "0 disables)"
        ),
    )
    parser.add_argument("suites", nargs="*")
    return parser


def _resolve_suite_timeout(
    parser: argparse.ArgumentParser,
    value: float | None,
    environ: dict[str, str],
) -> float:
    if value is None:
        raw = environ.get(SUITE_TIMEOUT_ENV)
        if raw is None:
            return DEFAULT_SUITE_TIMEOUT_SECONDS
        try:
            value = float(raw)
        except ValueError:
            parser.error(f"{SUITE_TIMEOUT_ENV} must be a number of seconds")
    if not math.isfinite(value) or value < 0:
        parser.error("suite timeout must be a non-negative finite number of seconds")
    return value


def _signal_process_group(process: subprocess.Popen[bytes], sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, sig)


def _terminate_process_tree(process: subprocess.Popen[bytes], grace_seconds: float) -> None:
    if _WINDOWS:
        process.kill()
        process.wait()
        return
    _signal_process_group(process, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=grace_seconds)
    _signal_process_group(process, signal.SIGKILL)
    process.wait()


def _run_pytest(
    command: list[str],
    env: dict[str, str],
    timeout: float,
    *,
    grace_seconds: float = TERMINATION_GRACE_SECONDS,
) -> int:
    if timeout == 0:
        return subprocess.call(command, env=env)
    process = subprocess.Popen(
        command,
        env=env,
        start_new_session=not _WINDOWS,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if _WINDOWS else 0,
    )
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(
            f"test suite exceeded its {timeout:g}s deadline; terminating process tree "
            f"(set {SUITE_TIMEOUT_ENV}=0 to disable or raise --suite-timeout).",
            file=sys.stderr,
            flush=True,
        )
        _terminate_process_tree(process, grace_seconds)
        return TIMEOUT_EXIT_CODE


def main(argv: Sequence[str] | None = None) -> int:
    """Run pytest for named development suites or one shared CI group."""
    parser = _parser()
    selection_args = list(sys.argv[1:] if argv is None else argv)
    if "--" in selection_args:
        separator = selection_args.index("--")
        pytest_args = selection_args[separator + 1 :]
        selection_args = selection_args[:separator]
    else:
        pytest_args = []
    arguments = parser.parse_args(selection_args)
    if arguments.ci_group and arguments.suites:
        parser.error("a CI group cannot be combined with development suites")
    if not arguments.ci_group and not arguments.suites:
        parser.error("select at least one development suite, all, or --ci-group")
    if "all" in arguments.suites and len(arguments.suites) != 1:
        parser.error("all cannot be combined with another suite")
    unknown = sorted(set(arguments.suites) - set(DEVELOPMENT_SUITES) - {"all"})
    if unknown:
        parser.error(f"unknown suite: {', '.join(unknown)}")

    if arguments.ci_group:
        selected = CI_GROUPS[arguments.ci_group]
    elif arguments.suites == ["all"]:
        selected = DEVELOPMENT_SUITES
    else:
        selected = arguments.suites
    files = (
        files_for_ci_group(arguments.ci_group, PROJECT_ROOT)
        if arguments.ci_group
        else files_for_suites(selected, PROJECT_ROOT)
    )
    environment = os.environ.copy()
    if "relaxng" in selected:
        environment["PYXSD_RUN_RELAXNG"] = "1"
    if "core" in selected:
        environment["PYXSD_RUN_SCHEMATRON"] = "1"
    timeout = _resolve_suite_timeout(parser, arguments.suite_timeout, environment)
    command = [sys.executable, "-m", "pytest", *files, *pytest_args]
    return _run_pytest(command, environment, timeout)


if __name__ == "__main__":
    raise SystemExit(main())
