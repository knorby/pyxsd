"""Release gates and the actual embedded changelog extraction command."""

import os
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
ROOT = Path(__file__).resolve().parents[1]


def _workflow(name):
    # BaseLoader leaves the YAML 1.2 key "on" as text, unlike YAML 1.1's bool.
    return yaml.load(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def test_release_runs_quality_workflows_before_build_and_publishes_before_github():
    jobs = _workflow("release.yml")["jobs"]
    expected = {
        "core": "ci.yml",
        "mcp": "mcp.yml",
        "integrations": "optional-integrations.yml",
        "docs": "docs.yml",
    }
    assert set(jobs["build"]["needs"]) == set(expected)
    for job, filename in expected.items():
        assert jobs[job]["uses"] == f"./.github/workflows/{filename}"
        assert "workflow_call" in _workflow(filename)["on"]
    assert jobs["publish"]["needs"] == "build"
    assert set(jobs["github-release"]["needs"]) == {"build", "publish"}
    steps = jobs["github-release"]["steps"]
    assert steps[-1]["with"]["body_path"] == "release-notes.md"
    assert "generate_release_notes" not in steps[-1]["with"]


def test_reusable_workflow_concurrency_does_not_cancel_the_release():
    workflows = ["release.yml", "ci.yml", "mcp.yml", "optional-integrations.yml", "docs.yml"]
    groups = [
        _workflow(name)["concurrency"]["group"]
        .replace("${{ github.workflow }}", "Release")
        .replace("${{ github.ref }}", "refs/tags/v1.3.0")
        .lower()
        for name in workflows
    ]
    assert len(groups) == len(set(groups))


@pytest.mark.parametrize(
    "filename",
    ["ci.yml", "mcp.yml", "optional-integrations.yml"],
)
def test_validation_workflows_push_only_from_develop(filename):
    triggers = _workflow(filename)["on"]
    assert triggers["push"]["branches"] == ["develop"]
    assert "pull_request" in triggers
    assert "workflow_call" in triggers


def test_core_coverage_and_xsts_run_as_concurrent_version_matrices():
    jobs = _workflow("ci.yml")["jobs"]
    supported = ["3.11", "3.12", "3.13", "3.14", "3.15"]
    test_job = jobs["test"]
    assert test_job["timeout-minutes"] == "${{ matrix.group == 'examples' && 20 || 10 }}"
    assert test_job["strategy"]["fail-fast"] == "false"
    assert test_job["strategy"]["matrix"] == {
        "python-version": supported,
        "group": [
            "core",
            "xslt-engine",
            "xslt-operations",
            "relaxng-schema",
            "relaxng-patterns",
            "relaxng-instances",
            "data",
            "examples",
        ],
    }
    coverage = next(
        step for step in test_job["steps"] if step.get("name") == "Run tests with coverage"
    )
    assert coverage["run"] == (
        'uv run --locked python scripts/test_suite.py --ci-group "${{ matrix.group }}" -- '
        "-n 4 --dist loadfile --cov --cov-branch --cov-report= --cov-fail-under=0"
    )
    assert coverage["env"]["COVERAGE_FILE"] == ".coverage.${{ matrix.group }}"
    artifact = next(
        step for step in test_job["steps"] if step.get("name") == "Upload coverage data"
    )
    assert artifact["with"]["name"] == (
        "coverage-data-${{ matrix.python-version }}-${{ matrix.group }}"
    )
    assert artifact["with"]["path"] == ".coverage.${{ matrix.group }}"
    assert artifact["with"]["include-hidden-files"] == "true"
    assert all("codecov" not in step.get("uses", "") for step in test_job["steps"]), (
        "suite jobs must not upload partial coverage"
    )

    coverage_job = jobs["coverage"]
    assert coverage_job["needs"] == "test"
    assert coverage_job["timeout-minutes"] == "5"
    assert coverage_job["strategy"]["matrix"]["python-version"] == supported
    download = next(
        step for step in coverage_job["steps"] if step.get("name") == "Download coverage data"
    )
    assert download["with"] == {
        "pattern": "coverage-data-${{ matrix.python-version }}-*",
        "path": "coverage-data",
        "merge-multiple": "true",
    }
    commands = "\n".join(step.get("run", "") for step in coverage_job["steps"])
    assert "validate_coverage_data" in commands
    assert "coverage combine coverage-data" in commands
    assert "coverage xml" in commands
    assert "coverage report --show-missing" in commands
    assert "--cov-fail-under=0" not in commands
    codecov = next(step for step in coverage_job["steps"] if "codecov" in step.get("uses", ""))
    assert codecov["with"]["files"] == "coverage.xml"
    assert codecov["with"]["flags"] == "python-${{ matrix.python-version }}"

    batch = jobs["batch-install"]
    assert batch["timeout-minutes"] == "10"
    assert batch["strategy"]["matrix"]["python-version"] == supported
    batch_command = next(
        step["run"]
        for step in batch["steps"]
        if step.get("name") == "Smoke-test installed base-only batch API"
    )
    assert "uv build --wheel" in batch_command
    assert "pyxsd-batch" in batch_command
    assert "tests/test_batch_parse.py tests/test_batch_example.py" in batch_command

    xsts_job = jobs["xsts"]
    assert xsts_job["timeout-minutes"] == "10"
    assert xsts_job["strategy"]["matrix"]["python-version"] == supported
    assert xsts_job["strategy"]["fail-fast"] == "false"
    assert "needs" not in xsts_job
    assert "Run the XSD Test Suite" not in {step.get("name") for step in test_job["steps"]}
    xsts = next(step for step in xsts_job["steps"] if step.get("name") == "Run the XSD Test Suite")
    assert xsts["env"]["PYXSD_RUN_XSTS"] == "1"
    assert xsts["env"]["PYXSD_XSTS_TIMEOUT"] == "180"
    assert "PYXSD_RUN_RELAXNG" not in xsts["env"]


def test_example_schema_cache_tracks_runner_temp_per_step():
    job = _workflow("ci.yml")["jobs"]["test"]
    assert "TMPDIR" not in job.get("env", {})
    steps = {step.get("name"): step for step in job["steps"]}
    cache = steps["Cache downloaded example schemas"]
    assert "${{ runner.temp }}/pyxsd-pipeline-cache" not in cache["with"]["path"].splitlines()
    assert "examples/gpx/schemas" in cache["with"]["path"].splitlines()
    assert "examples/docx/schemas" in cache["with"]["path"].splitlines()
    for name in (
        "Download example schemas",
        "Fetch the conformance corpus",
        "Run tests with coverage",
        "Benchmark the conformance corpus",
    ):
        assert steps[name]["env"]["TMPDIR"] == "${{ runner.temp }}", name
    assert steps["Run tests with coverage"]["env"]["COVERAGE_FILE"] == (
        ".coverage.${{ matrix.group }}"
    )


def test_suite_setup_is_scoped_to_the_group_that_needs_it():
    steps = _workflow("ci.yml")["jobs"]["test"]["steps"]
    core_steps = {
        "Resolve the pinned xsdtests corpus commit",
        "Cache the xsdtests corpus submodule",
        "Check out the xsdtests corpus",
    }
    example_steps = {
        "Cache downloaded example schemas",
        "Download example schemas",
        "Cache the conformance corpus",
        "Fetch the conformance corpus",
        "Benchmark the conformance corpus",
        "Upload conformance benchmarks artifact",
    }
    assert core_steps | example_steps <= {step.get("name") for step in steps}
    for step in steps:
        name = step.get("name")
        if name in core_steps:
            assert step["if"] == "matrix.group == 'core'", name
        elif name in example_steps:
            assert step["if"].startswith("matrix.group == 'examples'"), name


def test_workflows_do_not_assume_the_removed_in_tree_catalog_checkout():
    names = ("ci.yml", "mcp.yml", "docs.yml", "optional-integrations.yml")
    for name in names:
        workflow = _workflow(name)
        commands = "\n".join(
            step.get("run", "")
            for job in workflow["jobs"].values()
            if isinstance(job, dict)
            for step in job.get("steps", [])
            if isinstance(step, dict)
        )
        for forbidden in (
            "catalog/tests",
            "catalog/uv.lock",
            "cd catalog",
            "uv build catalog",
            "pyxsd-catalog",
            "pyxsd_catalog-",
        ):
            assert forbidden not in commands, (name, forbidden)
    assert "private-catalog-pandoc" not in _workflow("ci.yml")["jobs"]


@pytest.mark.parametrize("filename", ["ci.yml", "release.yml"])
def test_distribution_checks_run_the_offline_xslt_install_test(filename):
    steps = [
        step
        for job in _workflow(filename)["jobs"].values()
        for step in job.get("steps", [])
        if isinstance(step, dict)
    ]
    pinned = [
        step
        for step in steps
        if "pytest tests/test_distributions.py tests/xslt/test_distribution.py"
        in step.get("run", "")
    ]
    assert len(pinned) == 1, filename
    assert pinned[0]["env"]["PYXSD_DIST_DIR"] == "dist"
    if filename == "ci.yml":
        command = pinned[0]["run"]
        assert "uv sync --locked --extra mcp" in command
        assert (
            "uv pip install --python .venv/bin/python --reinstall defusedxml elementpath packaging cssselect2 tinycss2 webencodings"
            in command
        ), "cold uv caches must contain runtime packages for the offline archive probes"


def test_registry_publication_is_separate_from_github_and_uses_oidc():
    jobs = _workflow("release.yml")["jobs"]
    registry = jobs["mcp-registry"]
    assert registry["needs"] == "publish"
    assert "mcp-registry" not in jobs["github-release"]["needs"]
    assert registry["permissions"] == {"contents": "read", "id-token": "write"}
    commands = [step["run"] for step in registry["steps"] if "run" in step]
    assert commands.index("./mcp-publisher validate") < commands.index("./mcp-publisher publish")
    assert "./mcp-publisher login github-oidc" in commands
    assert "--registry registry.json" in commands[-1]


@pytest.mark.parametrize(
    ("changelog", "success"),
    [
        (
            "# Changelog\n\n## [Unreleased]\n\n## [1.3.0] - 2026-11-05\n\n### Fixed\n\n- A fix.\n\n## [1.2.1] - 2026-10-20\nOld.\n",
            True,
        ),
        ("# Changelog\n\n## [Unreleased]\n", False),
        ("## [Unreleased]\n\n## [1.3.0] - 2026-11-05\n\n", False),
        ("## [Unreleased]\n\n## [1.3.0] - 2026-11-05\nA\n\n## [1.3.0] - 2026-11-05\nB\n", False),
    ],
)
def test_release_extracts_only_the_matching_nonempty_dated_changelog(tmp_path, changelog, success):
    steps = _workflow("release.yml")["jobs"]["build"]["steps"]
    command = next(
        step["run"] for step in steps if step.get("name") == "Extract curated release notes"
    )
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    result = subprocess.run(
        ["bash", "-e", "-c", command],
        cwd=tmp_path,
        env=dict(os.environ, GITHUB_REF_NAME="v1.3.0"),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is success, result.stderr
    if success:
        assert (tmp_path / "release-notes.md").read_text(
            encoding="utf-8"
        ) == "### Fixed\n\n- A fix.\n"
    else:
        assert not (tmp_path / "release-notes.md").exists()
