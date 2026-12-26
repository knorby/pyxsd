"""Timeout protection for pyxsd's local test runs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_repository_pytest_config_sets_a_default_test_timeout() -> None:
    config = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    assert config["tool"]["pytest"]["ini_options"]["timeout"] == 600


def test_pytest_timeout_fails_a_hanging_test_quickly(tmp_path: Path) -> None:
    test_file = tmp_path / "test_hang.py"
    test_file.write_text("import time\n\ndef test_hang():\n    time.sleep(30)\n")
    environment = os.environ.copy()
    environment.pop("PYTEST_ADDOPTS", None)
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
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 1
    assert "Timeout (>1.0s) from pytest-timeout" in result.stdout
    assert time.monotonic() - started < 15
