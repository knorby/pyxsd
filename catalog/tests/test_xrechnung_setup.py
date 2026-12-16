"""Clean-cache proof for the documented CLI catalog fetch command.

The README fetch runs the installed console script from an empty cache root
using the documented remote budget and origin options. A second offline
invocation verifies the fetched pins with the same local source-byte budget
and recorded-origin authorization, without network or remote response budget
options.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from conftest import README_FETCH_REFS

CLI_TIMEOUT = 1500
README = Path(__file__).resolve().parents[1] / "README.md"


def _completed_failure(completed) -> str:
    return (
        f"command failed with exit {completed.returncode}\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )


def _readme_fetch_tokens() -> list[str]:
    text = README.read_text(encoding="utf-8")
    for block in re.findall(r"```sh\n(.*?)```", text, flags=re.DOTALL):
        if "pyxsd catalog fetch" in block:
            return block.replace("\\\n", " ").split()
    raise AssertionError("catalog/README.md has no fenced pyxsd catalog fetch block")


def test_documented_fetch_provisions_pinned_resources_from_empty_cache(documented_fetch):
    assert not documented_fetch.existed_before or documented_fetch.entries_before == ()
    assert documented_fetch.returncode == 0, _completed_failure(documented_fetch)
    assert documented_fetch.cache_root.is_dir()
    completed = subprocess.run(
        [
            str(documented_fetch.executable),
            "catalog",
            "verify",
            *README_FETCH_REFS,
            "--max-source-bytes",
            "70000000",
            "--allow-origin",
            "https://release-assets.githubusercontent.com",
            "--cache-root",
            str(documented_fetch.cache_root),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CLI_TIMEOUT,
    )
    assert completed.returncode == 0, _completed_failure(completed)


def test_readme_fetch_command_is_the_verified_command(documented_fetch):
    tokens = _readme_fetch_tokens()
    assert tokens[0] == "pyxsd"
    argv = list(tokens[1:])
    root_index = argv.index("--cache-root") + 1
    assert argv[root_index] == ".cache"
    argv[root_index] = str(documented_fetch.cache_root)
    assert tuple(argv) == documented_fetch.argv
