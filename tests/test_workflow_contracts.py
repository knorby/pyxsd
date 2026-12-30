"""Workflow action pins, lockfile enforcement, type-check, and Ruff contracts."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

ACTION_PINS = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
    "astral-sh/setup-uv": ("36300bab3f61b84e19f32b6bd26b7897f3c7e951", "v10.4.2"),
    "actions/cache": ("55cc8345863c7cc4c66a329aec7e433d2d1c52a9", "v6.1.0"),
    "actions/upload-artifact": ("cf430e030ddbb5b0abf93d22962f4752f3646cd9", "v7.0.2"),
    "actions/download-artifact": ("9000827ccba6bdab643e8b6fd33ac0654aef8333", "v8.0.2"),
    "codecov/codecov-action": ("303a32d7a59b442fa8d48b6a1cc6825c09c847a5", "v7.1.1"),
    "actions/configure-pages": ("45bfe0192ca1faeb007ade9deae92b16b8254a0d", "v6.0.0"),
    "actions/upload-pages-artifact": ("fc324d3547104276b827a68afc52ff2a11cc49c9", "v5.0.0"),
    "actions/deploy-pages": ("368f82528645a54fb793d4d04e342629a3f51346", "v5.0.1"),
    "sigstore/cosign-installer": ("881c63bd87e38389154debd8331404ce7ca8a3ab", "v4.1.4"),
    "softprops/action-gh-release": ("76df9a0d4636bcedaa4271df5a97749b18adabf5", "v3.0.6"),
    "pypa/gh-action-pypi-publish": (
        "7245906fb61fa33a13554f9d5fb856fe61758086",
        "v1.14.3",
    ),
}

USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<value>\S.*?)\s*$")
PINNED_REF = re.compile(r"^(?P<action>[^@]+)@(?P<sha>[0-9a-f]{40})\s+#\s+(?P<tag>\S+)$")

LOCKED_WORKFLOWS = (
    "ci.yml",
    "docs.yml",
    "docs-links.yml",
    "release.yml",
    "xslt.yml",
    "xsts.yml",
    "xpath.yml",
)


def _load_workflow(name: str) -> dict:
    return yaml.load(
        (WORKFLOWS / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def _values(node: object, key: str) -> list[str]:
    if isinstance(node, dict):
        values: list[str] = []
        for child_key, value in node.items():
            if child_key == key and isinstance(value, str):
                values.append(value)
            else:
                values.extend(_values(value, key))
        return values
    if isinstance(node, list):
        values = []
        for item in node:
            values.extend(_values(item, key))
        return values
    return []


def test_external_actions_are_sha_pinned_and_consistent() -> None:
    observed: dict[str, set[tuple[str, str]]] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        raw_text = path.read_text(encoding="utf-8")
        raw_refs: list[str] = []
        for line in raw_text.splitlines():
            match = USES_LINE.match(line)
            if match is None:
                continue
            value = match.group("value")
            if value.startswith("./"):
                continue
            pinned = PINNED_REF.match(value)
            assert pinned is not None, f"{path.name}: unpinned action reference {value!r}"
            action = pinned.group("action")
            sha = pinned.group("sha")
            tag = pinned.group("tag")
            assert action in ACTION_PINS, f"{path.name}: unexpected action {action}"
            assert (sha, tag) == ACTION_PINS[action], (
                f"{path.name}: {action} pinned at {sha} ({tag})"
            )
            observed.setdefault(action, set()).add((sha, tag))
            raw_refs.append(f"{action}@{sha}")

        structured_refs = sorted(
            value
            for value in _values(_load_workflow(path.name), "uses")
            if not value.startswith("./")
        )
        assert structured_refs == sorted(raw_refs), path.name

    assert all(len(pins) == 1 for pins in observed.values())
    assert observed == {action: {pin} for action, pin in ACTION_PINS.items()}


def test_locked_workflows_use_locked_resolution() -> None:
    command = re.compile(r"\buv\s+(?:run|sync)\b")
    for name in LOCKED_WORKFLOWS:
        checked = 0
        for run in _values(_load_workflow(name), "run"):
            for line in run.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                if command.search(line) is None:
                    continue
                checked += 1
                assert "--locked" in line, f"{name}: unlocked command {line.strip()!r}"
        assert checked > 0, f"{name}: no uv commands found"


def test_clean_environment_pytest_installs_include_timeout_plugin() -> None:
    checked = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _load_workflow(path.name)
        for job_name, job in workflow.get("jobs", {}).items():
            if not isinstance(job, dict):
                continue
            for run in _values(job, "run"):
                for line in run.splitlines():
                    if "uv pip install" not in line or "pytest" not in line:
                        continue
                    assert "pytest-timeout" in line, (
                        f"{path.name}:{job_name}: clean-env pytest install lacks pytest-timeout: "
                        f"{line.strip()}"
                    )
                    checked += 1
    assert checked >= 9


def test_ci_checks_root_lockfile() -> None:
    lock = _load_workflow("ci.yml")["jobs"]["lock"]
    commands = [line.strip() for run in _values(lock, "run") for line in run.splitlines()]
    assert "uv lock --check" in commands
    assert not any("catalog" in command for command in commands)


def test_current_mypy_is_one_dedicated_job() -> None:
    jobs = _load_workflow("mcp.yml")["jobs"]
    current = jobs["typecheck-current"]
    versions = [
        step["with"]["python-version"]
        for step in current["steps"]
        if isinstance(step.get("with"), dict) and "python-version" in step["with"]
    ]
    assert versions == ["3.12"]

    runs = _values(current, "run")
    assert any(
        '"${WHEEL}[mcp]"' in run and "mypy" in run and "types-defusedxml" in run for run in runs
    )
    assert any(
        line.strip() == ".venv/bin/python -m mypy src/pyxsd"
        for run in runs
        for line in run.splitlines()
    )

    for job_name, job in jobs.items():
        if job_name == "typecheck-current":
            continue
        assert all("mypy" not in run for run in _values(job, "run")), job_name

    matrix = jobs["mcp"]["strategy"]["matrix"]
    assert matrix["dependencies"] == ["minimum", "current"]
    assert matrix["python"] == ["3.11", "3.12", "3.13", "3.14", "3.15"]

    ci_typecheck_runs = _values(_load_workflow("ci.yml")["jobs"]["typecheck"], "run")
    assert any(
        "uv run --locked mypy src/pyxsd --exclude 'src/pyxsd/mcp/'" in run
        for run in ci_typecheck_runs
    )


def test_ruff_versions_align() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_pins = [
        requirement.split("==", 1)[1]
        for requirement in config["dependency-groups"]["dev"]
        if requirement.startswith("ruff==")
    ]
    assert len(dev_pins) == 1
    dev_pin = dev_pins[0]

    pre_commit = yaml.load(
        (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    revs = [
        repo["rev"]
        for repo in pre_commit["repos"]
        if repo["repo"].rstrip("/") == "https://github.com/astral-sh/ruff-pre-commit"
    ]
    assert len(revs) == 1
    pre_commit_pin = revs[0].removeprefix("v")

    workflow_pins = [
        version
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for version in re.findall(r"\buvx\s+ruff@([^\s]+)", path.read_text(encoding="utf-8"))
    ]
    assert workflow_pins
    assert all(version == dev_pin for version in [*workflow_pins, pre_commit_pin])
