"""Timeout protection for pyxsd's local test runs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

pytest.importorskip("pytest_timeout")


def _pytest_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("PYTEST_ADDOPTS", None)
    return environment


def test_repository_pytest_config_sets_a_default_test_timeout() -> None:
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    assert config["tool"]["pytest"]["ini_options"]["timeout"] == 600


def test_repository_pytest_config_has_no_unknown_option_warnings() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_timeout_protection.py",
            "--collect-only",
            "-q",
            "-W",
            "error",
            "-p",
            "no:cacheprovider",
        ],
        cwd=PROJECT_ROOT,
        env=_pytest_environment(),
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_pytest_timeout_fails_a_hanging_test_quickly(tmp_path: Path) -> None:
    test_file = tmp_path / "test_hang.py"
    test_file.write_text("import time\n\ndef test_hang():\n    time.sleep(30)\n")
    started = time.monotonic()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(test_file),
            "-q",
            "--timeout=1",
            "-p",
            "no:cacheprovider",
        ],
        cwd=tmp_path,
        env=_pytest_environment(),
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 1
    assert "Timeout (>1.0s) from pytest-timeout" in result.stdout
    assert time.monotonic() - started < 15


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker PID checks")
def test_xdist_timeout_reports_failure_and_cleans_up_workers(tmp_path: Path) -> None:
    worker_pids = tmp_path / "worker-pids"
    worker_pids.mkdir()
    (tmp_path / "conftest.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "\n"
        "def pytest_configure(config):\n"
        "    worker = os.environ.get('PYTEST_XDIST_WORKER')\n"
        "    if worker:\n"
        "        Path(os.environ['PYXSD_TEST_WORKER_PIDS'], worker).write_text(str(os.getpid()))\n"
    )
    test_file = tmp_path / "test_xdist_hang.py"
    test_file.write_text(
        "import time\n\ndef test_hang():\n    time.sleep(30)\n\ndef test_ok():\n    assert True\n"
    )
    environment = _pytest_environment()
    environment["PYXSD_TEST_WORKER_PIDS"] = str(worker_pids)
    started = time.monotonic()

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(test_file),
            "-n",
            "2",
            "--dist",
            "loadfile",
            "-q",
            "--timeout=1",
            "-p",
            "no:cacheprovider",
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 1
    assert "Timeout (>1.0s) from pytest-timeout." in result.stdout
    assert "1 failed, 1 passed" in result.stdout
    assert "node down" not in result.stdout + result.stderr
    assert time.monotonic() - started < 20
    pids = [int(path.read_text()) for path in worker_pids.iterdir()]
    assert pids
    deadline = time.monotonic() + 5.0
    for pid in pids:
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() >= deadline:
                pytest.fail(f"xdist worker {pid} survived the pytest run")
            time.sleep(0.02)
