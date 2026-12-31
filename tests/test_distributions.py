"""Opt-in checks of built archives, outside the source checkout.

Run with PYXSD_DIST_DIR pointing at a fresh ``uv build`` output directory.
"""

import email
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from scripts.check_mcp_registry import check_local, check_pypi

from pyxsd import __version__


def test_built_distributions_have_complete_sources_and_bundled_skills(tmp_path):
    directory = os.environ.get("PYXSD_DIST_DIR")
    if directory is None:
        pytest.skip("set PYXSD_DIST_DIR to freshly built distributions")
    dist = Path(directory).resolve()
    with tarfile.open(dist / f"pyxsd-{__version__}.tar.gz") as archive:
        names = archive.getnames()
        root = f"pyxsd-{__version__}/"
        assert root + "benchmarks/mcp_workflows.py" in names
        assert root + "server.json" in names
        assert root + "scripts/check_mcp_registry.py" in names
        assert root + "benchmarks/fixtures/mcp/catalog.xsd" in names
        for resource in (
            "src/pyxsd/xslt/resources/schema-for-xslt20.xsd",
            "src/pyxsd/xslt/resources/schema-for-xslt30.xsd",
            "src/pyxsd/xslt/resources/XMLSchema10.xsd",
            "src/pyxsd/xslt/resources/XMLSchema11.xsd",
            "src/pyxsd/xslt/resources/xml.xsd",
            "src/pyxsd/xslt/resources/LICENSE-W3C.txt",
            "src/pyxsd/xslt/resources/NOTICE.md",
        ):
            assert root + resource in names
        assert not any(name.startswith(root + "tests/xsts/corpus/") for name in names)
        assert not any(name.startswith(root + "tests/xpath/corpus/") for name in names)
        assert not any(name.startswith(root + "tests/xslt/corpus/") for name in names)
        assert not any(name.startswith(root + "docs/superpowers/") for name in names)
        # All members come from our freshly built source archive. Manual
        # extraction keeps this check compatible with Python 3.11's tar API.
        for member in archive.getmembers():
            assert member.isfile() or member.isdir()
            target = tmp_path / member.name
            assert target.resolve().is_relative_to(tmp_path.resolve())
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                assert source is not None
                target.write_bytes(source.read())
    environment = dict(os.environ, PYTHONPATH="")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/mcp/test_benchmarks.py"],
        cwd=tmp_path / f"pyxsd-{__version__}",
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "5 passed" in result.stdout
    with zipfile.ZipFile(dist / f"pyxsd-{__version__}-py3-none-any.whl") as wheel:
        names = wheel.namelist()
        for skill in (
            "pyxsd-cli",
            "pyxsd-development",
            "pyxsd-mcp",
            "pyxsd-xml-doctor",
            "pyxsd-xslt",
        ):
            assert f"pyxsd/skills/{skill}/SKILL.md" in names
        for resource in (
            "schema-for-xslt20.xsd",
            "schema-for-xslt30.xsd",
            "XMLSchema10.xsd",
            "XMLSchema11.xsd",
            "xml.xsd",
            "LICENSE-W3C.txt",
            "NOTICE.md",
        ):
            assert f"pyxsd/xslt/resources/{resource}" in names
        assert "pyxsd/css/__init__.py" in names
        assert "pyxsd/css/_selectors.py" in names
        entries = wheel.read(f"pyxsd-{__version__}.dist-info/entry_points.txt").decode()
        assert "pyxsd = pyxsd.__main__:main" in entries
        assert "pyxsd-mcp = pyxsd.mcp.__main__:main" in entries
        metadata = wheel.read(f"pyxsd-{__version__}.dist-info/METADATA").decode("utf-8")
        assert "<!-- mcp-name: io.github.knorby/pyxsd -->" in metadata
        message = email.message_from_string(metadata)
        extras = set(message.get_all("Provides-Extra") or ())
        assert {"jsonschema", "mcp-all"} <= extras
        requirements = [Requirement(raw) for raw in (message.get_all("Requires-Dist") or ())]
        jsonschema_requirements = {
            extra: [
                requirement
                for requirement in requirements
                if requirement.name == "jsonschema"
                and requirement.marker is not None
                and requirement.marker.evaluate({"extra": extra})
            ]
            for extra in ("jsonschema", "mcp-all")
        }
        for extra, matches in jsonschema_requirements.items():
            assert len(matches) == 1, extra
            assert matches[0].specifier == SpecifierSet(">=4.25,<5")
        base_names = {
            requirement.name
            for requirement in requirements
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""})
        }
        assert {"cssselect2", "tinycss2"} <= base_names
        assert "webencodings" not in {
            requirement.name for requirement in requirements if requirement.marker is None
        }
        check_pypi(
            check_local(Path(__file__).resolve().parents[1]),
            {
                "info": {
                    "name": message["Name"],
                    "version": message["Version"],
                    "description": message.get_payload(),
                    "requires_dist": message.get_all("Requires-Dist"),
                },
            },
        )
