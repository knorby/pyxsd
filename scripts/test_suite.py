"""Select pyxsd's functional test suites for development and CI."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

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

CI_GROUPS = {
    "core": ("core",),
    "xslt-engine": ("xslt-engine",),
    "xslt-operations": ("xslt-operations", "xpath"),
    "relaxng": ("relaxng",),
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
    parser.add_argument("suites", nargs="*")
    return parser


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
    files = files_for_suites(selected, PROJECT_ROOT)
    environment = os.environ.copy()
    if "relaxng" in selected:
        environment["PYXSD_RUN_RELAXNG"] = "1"
    command = [sys.executable, "-m", "pytest", *files, *pytest_args]
    return subprocess.call(command, env=environment)


if __name__ == "__main__":
    raise SystemExit(main())
